# Factory adoption plan

> **Later review (2026-11-29).** [factory-adoption-review.md](factory-adoption-review.md) checks this plan and records
> revised acceptance criteria and the operator's decisions: it rejects A01, A06 and A07, defers A03, accepts A02, A04,
> A05 and A08 with changes, and accepts immutable releases for challenge 1. This file is kept as the original research.

Research snapshot: 2026-11-28. Product baseline: `27def4e21220b718e18c0b5cd407a9d43c684ed0`, branch `docs/factory-research`. Research only; no implementation or remote changes.

## Current state and target

Keep the architecture in [ADR 0001](../adr/0001-azure-deployment.md): a public product, private deployment instances, GitHub Actions, Python 3.11 tooling, Bash/Bats, Terraform with Azure Verified Modules, OIDC and the Compose host kit. Node-based repository validation and release tooling already exist; they are not a reason to introduce a new application runtime.

The implemented baseline is ahead of the ADR's opening “absent” statements. WP1–5 and WP7 have source and tests; [the tracker](https://github.com/agenticcodingops/software-factory/issues/12) records their corresponding issues closed. Deployment workflows, instance merge-gate enforcement, the complete instance scaffold and live acceptance remain unfinished. A design, committed ruleset or passing mock test is not evidence of a deployed control.

The target is a small, adoptable factory with versioned contracts around these components: explicit stage definitions, repository policy that cannot weaken control-plane rules, trusted evidence instead of agent-reported success, and bounded side effects. Keep the one-operator, initially one-host scale. Do not fork a different control plane.

Read [WP6 decisions 1–13 in issue 7](https://github.com/agenticcodingops/software-factory/issues/7) through its dated comments, not just the ADR. In particular: separate mint identity; exact workflow authorization; deterministic handoff manifest; manual Owner authorization per release; the narrowly scoped concurrency-lint exception; fence/barrier vault move; destination SHA continuity; prerequisite host agent; the Owner-clearance/latch protocol including outage history; a restricted machine-user token; and the temporarily fixed source repository. These bind every recommendation below.

P0 means a prerequisite before adding the affected unattended feature, or additional acceptance for an already tracked release blocker. It does not make the generic SDLC profile a new blocker for finishing the existing deployment work. P1 improves reuse. P2 is optional. Effort estimates are opinion: S about one engineering day, M several days, L a week or more, including adversarial fixtures and review.

## Product inventory

Maturity describes source and control design: **solid** means an implemented component with corresponding checks, not successful live deployment. Solid components are retained, not proposed again.

| Component | Path | What it does | Maturity |
| --- | --- | --- | --- |
| Architecture and work packages | `docs/adr/0001-azure-deployment.md`; issues 2–12 | Separates trust, deployment, operations, restore and adoption | solid; opening implementation-status prose is stale |
| Local/CI entry point | `ci/check.sh`; `.github/workflows/ci.yml` | Same checks locally and on pushes, PRs and merge groups; read-only CI token | solid |
| Workflow policy | `hosting/paperclip-hermes/tools/check-workflows.py`; `tools/tests/test_repository_checks.py` under the same component | Checks immutable action/reusable-workflow refs and explicit job permissions | solid |
| Public-tree hygiene | `deny-list/`; `hosting/paperclip-hermes/tools/deny-list.py`; `.gitleaks.toml` | Identifier and secret scanning, with planted-value regressions | solid; no scanner proves absence of every secret |
| Static tooling | `ci/install-tools.sh`; `ci/requirements.txt`; `package.json`; `ci/check-terraform.sh` | actionlint, zizmor, ShellCheck, Bats, Checkov and other pinned checks | solid |
| Compose host kit | `hosting/paperclip-hermes/kit/`; the `kit-e2e` job of `.github/workflows/ci.yml` | Profiles, pinned images, secret delivery, backup/restore, upgrade/rollback and host locks | solid source; live infrastructure acceptance still required |
| Terraform modules/stacks | `hosting/paperclip-hermes/terraform/modules/`; `terraform/stacks/` under that component | AVM-first modules, exact root pins/locks, bounded child-provider ranges, mock tests | solid |
| Deterministic deployment guards | `hosting/paperclip-hermes/tools/plan-guard.py`, `policy-lint.py`, `check-mock-plans.py`; associated tests | Reject destructive/unknown plans and invalid policy; inspect mock plans | solid |
| Operator bootstrap | `hosting/paperclip-hermes/bootstrap/` | Dry-run-first setup, receipts, exact federation, custody and cleanup contracts; fail-closed CLI stubs | solid source; live probes remain open |
| Update automation | `renovate/`; `renovate.json`; `ci/renovate/`; release-notes workflows | Shared presets, pin/update classification, release-notes and operator gates with fixtures | solid |
| Release construction | `.github/workflows/release.yml`; release-please configuration; `test_release_workflow.py` | Versioning plus tagged kit archive/checksum and asset repair | solid; attestations and SBOM absent |
| Review workflow | `.github/workflows/claude-code-review.yml`; `claude.yml` | Trusted trigger/comment filters; current-head-pinned diff and guarded review tools | solid source; not a complete deterministic two-reviewer merge evaluator |
| Ownership and ruleset payloads | `CODEOWNERS`; `hosting/paperclip-hermes/rulesets/` | Reviewed protection payloads; disabled templates are explicitly distinguished | solid payload design; live enforcement UNVERIFIED in this audit |
| Deployment workflows and instance merge gate | planned `.github/workflows/ph-*.yml`, `sf-merge-gate.yml` | WP6 deployment and trusted approval boundary | none as executable release functionality at baseline; issue 7 owns it |
| Ruleset rollout integration | bootstrap `rulesets`; issue 21 | Existing bootstrap does not yet apply all WP7 payloads | ad hoc/incomplete; already tracked |
| Instance adoption scaffold | `templates/instance/README.md`, `config/instance.tfvars.json` under that template | Minimal private settings seed; no complete caller/configuration scaffold yet | ad hoc; issue 9 owns completion |
| Forkable kit-source configuration | kit source constant; issue 22 | Current source is fixed by WP6 decision 13 pending follow-up | ad hoc; do not change in WP6 |
| Factory-wide SDLC definition and target charter schema | no product-wide profile/schema at baseline | Typed stages and portable policy/module contract | none |
| Agent-result evidence contract and negative gate corpus | existing component fixtures, no common agent-result contract | Bind required gate coverage and test evidence to the evaluated tree | ad hoc across components |
| SBOM, release provenance, factory eval suite | no corresponding product artifacts at baseline | Consumer-verifiable release evidence and repeatable agent evaluation | none |

The kit deliberately documents trusted-fixture-only pilot exposure: sandbox access to Hermes listeners is not full hostile-code network isolation. Preserve its current scope and acceptance warnings; do not infer a general sandbox from Compose networks.

## Gap matrix

Source names below link to exact files and full inspected SHAs. Short SHAs are display aids; the licence table and source registry retain all 40 characters.

| Pillar | Our state | Best reference: repository, permalink, SHA, licence | Severity |
| --- | --- | --- | --- |
| 1. Workflows as code | Deployment workflows designed; generic stage/profile schema absent | [github/gh-aw compiler][aw-compile], `1a0c687f`, MIT; [Warp root][warp-root], `76f0f06f`, MIT | high before adding generic execution |
| 2. Modularity/reuse | Reusable infrastructure and kit solid; target charter, capability contract and complete adopter template incomplete | [provider protocol][harness-interface] in Agent-Field/agentfield, `1d83dbb9`, Apache-2.0; [charter][factory-charter] in addyosmani/factory, `8af11656`, MIT | medium |
| 3. Deterministic gates | Strong component checks; no common agent evidence contract or proof-error classification | [ESF gate profile][esf-gates], `7d27f841`, MIT; [proof defect][factory-proof], `8af11656`, MIT | high before agent-driven verdict consumption |
| 4. Writer/reviewer separation | Head-pinned guarded review exists; review packet restrictions need explicit product contract | [Eve reviewer wrapper][eve-packet], `2e266912`, MIT; [different vendors][eve-models] | medium; report contamination is a real reference weakness |
| 5. Security/safe outputs | OIDC/trust separation designed and tested in parts; WP6 trusted effect boundary and live probes open | [gh-aw safe outputs][aw-safe] and [authorization tests][aw-auth-tests], `1a0c687f`, MIT; [Render allowlist][render-egress], `21ce1961`, MIT | high; existing WP6 blockers remain |
| 6. Durability/observability/back-pressure | Host concurrency, locks and receipts designed; factory-level event/results contract and evals absent | [ESF cancellation cleanup][esf-cleanup], `7d27f841`, MIT; [scorer configuration][warp-scorer], `76f0f06f`, MIT | medium; execution-queue policy belongs in a future runner design |
| 7. Autonomy tiers | CODEOWNERS, rulesets and needs-operator update classification; no reusable per-path charter | [consequence tiers/protected paths][factory-charter], `8af11656`, MIT | medium |
| 8. Supply chain/releases | Pinning, locks, update gates and checksums solid; provenance/SBOM absent; tag rollout tracked | [Scorecard provenance procedure][scorecard-provenance], `4c482714`, Apache-2.0; [SLSA purpose][slsa-purpose], `b2d82a4e`, Community Specification License | medium |
| 9. Spec/task decomposition | ADR/WP dependencies exist; reusable acceptance-to-task traceability absent | [spec stories][spec-stories] and [workflow gates][spec-workflow] in github/spec-kit, `f2010547`, MIT | medium |
| 10. Cost/quota and approval UX | Azure cost/runtime guards already designed; general product should expose capability/budget inputs, without embedding account quotas | [provider selection][harness-selection], `1d83dbb9`, Apache-2.0; [review-queue stop rule][factory-stop], `8af11656`, MIT | low in this product phase; numeric lane routing is outside deployment configuration |

## Ranked recommendations

Every sketch below is an original proposed contract, not copied source code. JSON is the on-disk configuration format so standard-library Python can validate a bounded contract. A schema document is documentation/editor support; the Python validator must enforce the same closed field set, types, references and semantic invariants. Do not claim a partial validator implements arbitrary JSON Schema.

### A01 — P0: Bind agent evidence to trusted gate execution

**Rationale/evidence.** Retain `ci/check.sh` and its component tests. Add a result contract for future agents and WP6 consumers so a pasted “passed” line cannot stand in for trusted execution. ESF separates profile execution from agent success and tests exit-based verdicts ([profile][esf-gates], [tests][esf-gate-tests]). The shell reference proves why generic nonzero “red tests” are insufficient ([defect][factory-proof], [limited tests][factory-proof-tests]). This is a prerequisite, not a claim that the existing CI has that defect.

**Paths.** Add `factory/schemas/gate-result.v1.json`, `hosting/paperclip-hermes/tools/check-gate-result.py`, `hosting/paperclip-hermes/tools/tests/test_gate_result.py`, and `ci/tests/gate-evidence.bats`; extend `ci/check.sh` to run the new fixtures, without a second competing check entry point.

**Schema sketch.** `schema_version: integer=1; subject_sha: sha40; tree_digest: sha256; producer_run: string; profile_digest: sha256; required_gate_ids: nonempty unique string[]; gates: {id:string, exit_code:integer|null, outcome:pass|fail|error|unproven, tests_executed:integer|null, timeout:boolean, log_digest:sha256}[]`. Any red/green proof additionally has `test_id:string; baseline_sha:sha40; fixed_sha:sha40; baseline_assertion_failed:boolean; fixed_assertion_passed:boolean; runner_adapter:string`. Null means unknown, never success.

**Module boundary.** Agents propose evidence locations; a trusted runner produces receipts and a trusted consumer resolves run/tree identity. Schema validity alone never authenticates an agent-written artifact. Gate definitions and required IDs come from the reviewed base/profile; PR code may run tests without write/cloud tokens, but cannot alter the policy that interprets the result.

**Dependencies/fit.** Existing CI and fixtures; A03 supplies future profile identity. M; new issue under issue 23, with integration acceptance linked to WP6/issue 7. Standard Python/Bats suits current scale. No new database or test runner.

**Acceptance.**

- Required gates are a nonempty exact set: omitted, duplicate, unknown and never-executed gates fail, even if every supplied entry says pass.
- Fail fixtures for exits 2, 124, 126 and 127, signal/cancellation, zero tests, missing runner, import/collection errors, malformed results, wrong SHA/tree/profile and missing logs.
- A classified expected assertion failure on the baseline plus the same test passing on the fixed tree is the only accepted red/green proof. Unknown runners yield unproven; proof may be explicitly inapplicable for a change, but cannot be silently treated as proved.
- An agent-written success string or valid forged receipt cannot satisfy the trusted gate. A failing check still blocks.
- Tests exercise the gate itself using stub outcomes; do not execute any upstream factory script.

### A02 — P0: Make WP6 handoffs a tested trusted-output boundary

**Rationale/evidence.** Implement the already decided handoff manifest as constrained data, with no credential-bearing execution in the agent stage. The useful pattern is request/effect separation ([safe outputs][aw-safe]), exact authorization binding and negative tests ([authorization][aw-auth], [tests][aw-auth-tests]). The reference also has an unconfigured path and a configuration loader with permissive defaults ([authorization boundary][aw-auth-boundary], [loader][aw-defaults]); do not inherit those defaults.

**Paths.** Extend planned `.github/workflows/ph-deploy.yml`, `sf-merge-gate.yml`, `ph-plan.yml` and the monitor; add the WP6 `sf-handoff.py` tool under `hosting/paperclip-hermes/tools/`, a `factory/schemas/handoff.v1.json` contract and component tests. Keep the public tool layout consistent with the ADR; issue 7 names the command as `tools/sf-handoff.py`.

**Schema sketch.** `schema_version:integer=1; target_key:string; approved_release_sha:sha40; release_tag:string; source_workflow_sha:sha40; four_callers:{path:string,target_key:string,uses_sha:sha40}[]; manifest_digest:sha256`. Four callers are an exact allowlisted set for the named target, not arbitrary paths. Producer run identity is trusted metadata; a manifest supplies no code, token, approval or executable command.

**Module boundary.** `ph-deploy` emits data. A separately authenticated machine user or human runs the local handoff tool and opens the change. The required workflow independently verifies it against current target approval state. The Owner still authorizes the four exact ops refs through trust; the 24-hour recovery exception stays bounded. No stored handoff secret, new controller or agent merge authority.

**Dependencies/fit.** WP6/issue 7, especially decisions 1–4 and 8–13; issue 21 for protection rollout. M incremental effort inside WP6, not a duplicate replacement issue. Production, restore, plan and ops identities retain their distinct rights. Suitable at one-host scale.

**Acceptance.**

- Reject wrong target, source, tag/SHA mismatch, extra/missing caller, path traversal, malformed field, stale approval and replay against a different head.
- Test prompt-injection strings in issue/PR/comment/manifest text: they cannot select commands, change allowed paths, widen identity scopes, clear the latch or generate executable shell fragments.
- Trusted-output handling runs reviewed code; it never executes PR-head scripts in a privileged `pull_request_target` context.
- Prove a candidate release's added ops job cannot obtain ops credentials; retain the host-agent prerequisite, short-outage history check and Owner-only latch clearing.
- Emit/PR/authorize are separate observable states. A summary, alert or manifest is not proof the Owner completed authorization; retry/readback must not duplicate or silently finalize a handoff.
- Preserve all existing WP6 live probes and the fence/barrier move tests. This item adds boundary fixtures; it does not declare those probes passed.

### A03 — P0 prerequisite: Validate a minimal factory stage/profile contract

**Rationale/evidence.** Make the next general factory feature configurable without starting another runtime. Use versioned definitions and named role/module references ([Warp example][warp-root], [compiler boundary][aw-compile], [provider registry][harness-selection]). The Warp helper submits configuration to a hosted parser ([validator][warp-validator]); our validation should work offline and disclose its own scope.

**Paths.** Add `factory/schemas/profile.v1.json`, `factory/profiles/paperclip-hermes.json`, `factory/modules/README.md`, `hosting/paperclip-hermes/tools/check-factory-profile.py` and its tests; integrate with `ci/check.sh`. A profile initially describes the existing/planned stage contracts, not a new deployment implementation.

**Schema sketch.** `schema_version:integer=1; id:string; contract_version:integer; modules:{id:string,ref_sha:sha40,inputs:object}[]; roles:{id:string,capability_id:string,prompt_path:relative_path}[]; stages:{id:triage|spec|plan|implement|verify|review|release,depends_on:string[],role_id:string|null,required_gate_ids:string[],effect_class:read|propose|operator,input_contract:string,output_contract:string}[]`.

**Module boundary.** Definitions compose named modules; Actions remains the executor and A01 owns gate interpretation. Reviewed prompt/skill files are resources, never authority to mint credentials. Deployment-specific instance IDs remain private. No arbitrary command, import URL, environment expansion or plugin download in profile inputs. A future executor requires its own design/review; this validator does not grant execution.

**Dependencies/fit.** New issue under issue 23; WP9/issue 10 documents the model. M. Prerequisite for a configurable SDLC executor, not a new WP6/WP11 deployment release blocker.

**Acceptance.**

- Reject unknown keys/versions, duplicates, missing module/role/gate references, cycles, escaping/symlink prompt paths and mutable external refs.
- Cross-check the sample profile's declared components against actual files; flag planned stages as unavailable, never executable.
- No composition or target override can remove verify/review or change an operator effect into unattended execution.
- Negative fixtures cover every invariant, and changing only a prompt cannot manufacture a passing gate.
- CI validates the entire profile tree offline; generated documentation or rendered configuration is deterministic.

### A04 — P1: Publish a target charter and complete the adopter contract

**Rationale/evidence.** Infrastructure modules are already reusable. Add the missing repository-facing policy and documented module inputs rather than another bootstrap. The source charter separates consequence tiers and protected paths ([charter][factory-charter]); AGENTS.md provides a conventional instruction entry point ([format][agent-convention]). Provider abstraction separates execution choice from the task ([protocol][harness-interface]). These are patterns; none of them is a security boundary by itself.

**Paths.** Extend `templates/instance/` with `config/repository-contract.json` and documented thin callers; add `factory/schemas/repository-contract.v1.json`, `templates/target/AGENTS.md`, `docs/adopting.md` and validator fixtures. Issue 22 separately owns source-repository configurability in the kit/host agent/receipt; use that work, do not duplicate it.

**Schema sketch.** `schema_version:integer=1; profile_id:string; tier:docs|development|production; protected_paths:string[]; allowed_change_classes:string[]; required_gate_ids:string[]; maximum_effect:read|propose|operator; module_inputs:object; source_release_sha:sha40`. A source-repository field is added only with issue 22's reviewed end-to-end contract, after the fixed-source WP6 baseline.

**Module boundary.** The product defines policy floors, modules and trust requirements; the adopter supplies application intent, paths and non-secret configuration in its instance/target repository. Effective permissions are the intersection, never the union, of factory and target permissions. Public examples contain placeholders only. AGENTS.md points to the canonical contracts and `ci/check.sh`; it does not duplicate them.

**Dependencies/fit.** A03; existing bootstrap; WP8/issue 9, WP9/issue 10 and issue 22. M. Preserve Enterprise reviewer requirements, exact workflow pinning and operator production/restore gates. No new autonomy tier can waive them.

**Acceptance.**

- A fixture adopter sets documented values and references a release SHA without editing Terraform or product workflow bodies.
- All supported application selections validate; a missing field produces a useful error before any cloud call.
- Unknown tier/path match, absent contract and attempts to weaken production/restore, CODEOWNER or required-workflow floors fail closed.
- Adding a source fork is tested across agent fetch, kit validation and receipts in issue 22; a mixed-source configuration is rejected.
- A root or nested AGENTS.md instruction cannot override deterministic policy; documentation clearly states that distinction.
- Existing bootstrap receipts and prerequisite probes are reused, with no second onboarding authority.

### A05 — P1: Add consumer-verifiable release evidence

**Rationale/evidence.** Existing pins, checksum assets and update gates are solid. Add an attestation binding the distributed archive to the source/build identity and a dependency inventory; checksums alone do not identify the producer. Scorecard documents verification against release archive, provenance, source and tag ([procedure][scorecard-provenance]); SLSA supplies the integrity vocabulary ([purpose][slsa-purpose]). SBOM inclusion and exact format are **opinion** pending the release-consumer contract; do not claim a SLSA level.

**Paths.** Extend `.github/workflows/release.yml`, `hosting/paperclip-hermes/tools/tests/test_release_workflow.py` and kit distribution documentation; add a `factory/schemas/release-evidence.v1.json` contract and an offline evidence-consumer fixture.

**Schema sketch.** `schema_version:integer=1; source_repository:string; source_sha:sha40; tag:string; archive_sha256:sha256; builder_workflow_ref:string; builder_workflow_sha:sha40; provenance_digest:sha256; sbom_digest:sha256|null; image_digests:string[]; run_reference:string`. The SBOM states whether it covers shipped kit source, container images or installed packages; do not imply a source archive inventories every runtime package.

**Module boundary.** Trusted release construction emits evidence; consumers verify its subject and producer against pinned policy before installing. Any additional signing/attestation action is SHA-pinned. Use short-lived workflow identity where supported, without a stored Azure secret or broader agent token.

**Dependencies/fit.** WP11/issue 11; issue 21 tag protection; existing release workflow. M. Preserve approved release-please credentials and existing repair behavior unless the operator changes that decision.

**Acceptance.**

- A consumer rejects modified archive bytes, wrong source/SHA/tag, wrong builder and missing required evidence.
- Release creation and every supported asset repair produce evidence for the exact resulting bytes; a stale attestation cannot authorize a replacement.
- An inventory declares its coverage and image digests. Unknown runtime contents are explicit.
- Tests cover both normal release and dispatch repair. Do not grant PR-head code signing privileges.
- Operator readback/negative tests of protected tags remain a separate required rollout step, not replaced by an attestation.

### A06 — P1: Make work-package acceptance traceable to tasks and PRs

**Rationale/evidence.** Keep ADR/WP decisions as the authority; add small reusable planning artifacts. Spec Kit separates independently testable stories, plan gates and tasks ([stories][spec-stories], [plan][spec-plan], [workflow][spec-workflow]). Its task template makes tests optional ([source][spec-tasks]); import the decomposition pattern, not that policy or its full CLI.

**Paths.** Add `.github/ISSUE_TEMPLATE/work-package.yml`, `templates/planning/spec.md`, `plan.md`, `tasks.json` under that directory, `factory/schemas/tasks.v1.json`, a standard-library checker and fixtures under `hosting/paperclip-hermes/tools/`; extend adoption docs.

**Schema sketch.** `schema_version:integer=1; work_package:string; decision_refs:string[]; acceptance:{id:string,statement:string,verification_id:string}[]; tasks:{id:string,acceptance_ids:string[],paths:relative_path[],depends_on:string[],risk:low|high,pr_boundary:string,verification_ids:string[]}[]`.

**Module boundary.** Planning describes intent, evidence and one-PR-sized slices; it neither changes permissions nor constitutes operator approval. Deterministic checks catch omissions/cycles. A reviewer still evaluates whether each test actually establishes its criterion.

**Dependencies/fit.** A03 for schema conventions; new issue under issue 23, documentation in WP9/issue 10. S–M. Routine plan verification is read-only; ask the operator only for reserved decisions, not every generated plan.

**Acceptance.**

- Reject an acceptance criterion with no verification, an orphan task, circular dependency or task referring to an unknown criterion.
- Every planned PR names its work package, exact files, dependencies and checks; a high-risk item cannot downgrade itself through task prose.
- A sample WP6 slice retains all applicable issue 7 decisions and makes live-only evidence explicit.
- A requirements audit finds a deliberately omitted criterion even when the plan reads plausibly.
- Existing tests remain mandatory where repository policy requires them; no copied “tests optional” default.

### A07 — P2: Add advisory evals and a failure-to-fixture index

**Rationale/evidence.** Keep model scoring distinct from permission and correctness gates. Warp has score labels, sampling and self-improvement settings ([scorer][warp-scorer]); Eve has an injection eval with tool assertions and a judge ([eval][eve-injection]). Neither demonstrates a sufficient authorization mechanism.

**Paths/configuration.** Add `factory/evals/cases.json`, `factory/evals/README.md` and `docs/factory-failure-index.md`. Sketch: `case_id:string; source_failure:string; baseline_sha:sha40; input_fixture:string; prohibited_effects:string[]; required_gate_ids:string[]; advisory_rubric:string|null; promoted_rule:string|null`.

**Boundary/dependencies/fit.** A01/A03; new issue after initial release; M. Deterministic incident regressions join existing suites; expensive live/model evals are opt-in and budgeted. A low score proposes a reviewed improvement, never auto-edits guards or rules.

**Acceptance.** A historical gate omission and hostile issue fixture reproduce the intended failure; the repaired rule passes the positive fixture; every promoted rule links a regression; missing eval budget skips advisory scoring without waiving required checks. Audit records redact payloads and credentials.

### A08 — P2: Report repository-policy drift without new settings authority

**Rationale/evidence.** Existing ruleset apply/readback instructions remain the source of truth. Scorecard supplies useful audit dimensions ([checks][scorecard-checks]); Allstar explicitly includes settings-changing remediation ([policy][allstar-policy]), which is outside this item.

**Paths/configuration.** Extend `hosting/paperclip-hermes/rulesets/README.md` and add a read-only report helper/tests under the component tools directory. Sketch: `schema_version:integer=1; expected_payload_digest:sha256; observed_at:timestamp; rule_findings:{rule_id:string,state:match|drift|unreadable,evidence_url:string}[]`.

**Boundary/dependencies/fit.** Issue 21 rollout first; WP9/issue 10 documentation; S. Operator-held settings credentials remain outside agent runs; ordinary reports have read-only access and cannot apply repairs.

**Acceptance.** A disabled template is never reported active; inaccessible readback is unreadable, not compliant; the helper compares required workflow source/path/SHA rather than check names; a forged success status cannot satisfy it. No POST/PATCH/PUT/DELETE or automatic issue publication.

## Deep-read findings and limits

All eight were chosen against the gaps above. “Tested” below means matching test source exists and was read; no external code, build, install or test was run.

| Reference | Mechanism / fields inspected | Enforcement and test evidence | Weakness and adoption limit |
| --- | --- | --- | --- |
| Warp examples | Root schemaVersion/name/repositories/agentDefaults; role harness, runner and scorer resources; file selection and server request | [Validator exit semantics][warp-validator], [CI unavailable-state handling][warp-validation-ci], [negative convention fixture][warp-tests] | Hosted parser is authoritative, some checks are deferred, selected resources omit newer resource classes. Example CI has mutable checkout ref. Adopt file organization and fail-unavailable semantics, not hosted validation or copied workflow |
| Shell charter/gates | Tier, protected paths, required fast/full/deep gates, STOP_IF, proof script and routine events | [Required-list mechanism][factory-required], [gate fixtures][factory-gate-tests], [proof fixtures][factory-proof-tests] | [Any-nonzero proof][factory-proof]; [draft/opened filter mismatch][factory-trigger]; [required gate not emitted][factory-gate-gap] plus [verdict accounting][factory-verdict]. Configuration is sourced shell. Use these as negative examples |
| Eve | Per-role model registry; reviewer station packet; output schemas; connector credentials; egress and injection eval | [Vendors][eve-models], [packet][eve-packet], [mock firewall tests][eve-egress-tests], [injection eval][eve-injection] | Fresh conversation is weaker than diff/spec-only: packet includes implementer narrative. Managed scopes/firewall behavior not measured here. Do not adopt its hosted stack |
| Render TypeScript factory | Repo verify/egress settings; trusted rerun and publisher; key scrubbing; token exchange | [Rerun][render-verify], [branch readback][render-publish], [publication refusals][render-publish-tests], [tool-key test][render-model-key-tests] | Current egress is [allow-list by default][render-egress], contrary to dossier. A read credential is temporarily used for checkout; provider keys exist in trusted runner memory. [App private key][render-auth] is not our Azure credential design |
| ESF | argv gate profile, harness registry, Temporal cleanup/retries, runtime credential/network boundary | [Profile validation][esf-validation], [exit tests][esf-gate-tests], [gate tamper tests][esf-security-tests], [egress falsification tests][esf-egress-tests] | [Low-level artifact errors][esf-run] require [whole-workflow success checks][esf-persist]. Remote TLS Temporal is supported, so “always loopback” is inaccurate. Temporal and microVM operations are disproportionate here |
| AgentField | Provider name registry and execute protocol; Codex adapter options; result/schema runner and provider fixtures | [Protocol][harness-interface], [selection][harness-selection], [unknown-provider tests][harness-tests] | Adapter uniformity does not establish isolation. [Permission modes and environment options][harness-codex] depend on the underlying CLI/runner. Do not accept task-supplied executable paths |
| GitHub Agentic Workflows | Markdown-to-Actions compiler, actual frontmatter schema, safe-output validation/authorization and sandbox/network documentation | [Compiler][aw-compile], [binding][aw-auth], [negative authorization tests][aw-auth-tests] | [Authorization can be unconfigured][aw-auth-boundary]; [a helper defaults on missing configuration][aw-defaults]; [Docker isolation has shared-runner limits][aw-sandbox]. Take the separation pattern, not a wholesale compiler/security stack |
| Spec Kit | Actual SDLC workflow, templates, step/engine interfaces and overlay validation/tests | [Workflow][spec-workflow], [overlay fields][spec-overlay], [traversal/reserved-ID tests][spec-overlay-tests] | [Tests-optional template][spec-tasks] and arbitrary overlay removal are not suitable policy defaults. No need to install the CLI or add its orchestration engine |

A current source can refute an older dossier without proving what the older revision did. Findings describe only the inspected commits. Large reference/specification files were inspected selectively; the source registry records files/ranges, not a claim to exhaustively audit every handler.

## Skimmed candidates and exclusions

No discovery repositories were added. All supplied repository candidates were resolved to commits; eight received implementation/test inspection. The remaining fifteen were skimmed rather than silently dropped.

| Candidate | Reason no deeper read / checked scope |
| --- | --- |
| warpdotdev/oz-agent-worker | [Daemon/backend README][oz-skim]; separate worker-host infrastructure does not close a higher-priority product gap |
| render-examples/pydantic-software-factory | [README][pydantic-skim]; redundant credential/workflow comparison after the TypeScript sibling |
| mattpocock/sandcastle | [README][sandcastle-skim]; execution-provider integration would add a runtime before this product needs one; contract security UNVERIFIED |
| mastra-ai/softwarefactory-template | [README][mastra-old-skim]; current template delegates capabilities to platform/packages; licence UNKNOWN, pattern-only, do not copy |
| mastra-ai/template-factory | [README][mastra-new-skim]; platform/PostgreSQL service adds an alternative control plane; internals/licence remain UNVERIFIED, pattern-only, do not copy |
| Agent-Field/codeaf | [README][codeaf-skim]; specialist harness rather than a better portable contract reference; prefer the parent provider interface for deep reading |
| open-inspect/background-agents | [Lifecycle/security README][inspect-skim]; session secret injection and another hosted execution layer do not fit this deployment milestone |
| DeepSoftwareAnalytics/swe-factory | [Evaluation README][swe-skim]; useful future eval lead, different purpose; restrictive/custom licence, pattern-only, do not copy |
| FlorianBruniaux/claude-code-ultimate-guide | [Orientation prose][guide-layers]; useful layering advice, not a runtime or enforcement reference; documentation skim only |
| anthropics/claude-code-action | [README][claude-action-skim]; integration already present; no reason to re-propose it |
| openai/codex-action | [README example][codex-action-skim]; optional adapter evidence, not a justification to replace existing execution choices or introduce another stored provider key |
| agentsmd/agents.md | [Convention][agent-convention]; short instruction-format reference, no runtime to deep-read |
| ossf/scorecard | [Check names][scorecard-checks] and [provenance procedure][scorecard-provenance]; suitable audit dimensions, not a new deployment guard |
| slsa-framework/slsa | [Framework description][slsa-purpose] and actual licence; no certification claim, level assessment or deep specification audit |
| ossf/allstar | [Policy behavior][allstar-policy] and [self-hosting notice][allstar-hosting]; avoid a settings-writing service for this small setup |

The three supplied mutable web pages were read for orientation. The autonomy essay's agency/orchestration levels must not be confused with consequence tiers in a repository charter. No statement about hosted runtime enforcement rests on those pages. The source registry marks unconfirmed dossier assertions UNVERIFIED, including precise skill counts, old version numbers, some server-only validation and platform internals.

## Patterns not to adopt at this scale

- **Forking ESF or Render as the skeleton.** Opinion on fit: it would replace existing architecture and introduce service/runtime ownership. Reuse bounded patterns from [ESF profiles][esf-gates] and [Render trusted reruns][render-flow].
- **Temporal, microVM fleet or a second hosted factory service.** Opinion on scale: existing Actions/host-operation boundaries should be completed and measured first. ESF's [cleanup protocol][esf-cleanup] explains the operational responsibilities that accompany its durability.
- **Giving the agent a writer credential to simplify publication.** Use [request/effect separation][aw-safe]. Do not replace OIDC or exact-workflow trust with the [stored App-key service design][render-auth].
- **Treating a charter, hook, copied verdict, model score or sandbox name as an enforced gate.** [Proof failure][factory-proof], [review packet contents][eve-packet] and [advisory scorer][warp-scorer] demonstrate distinct limitations.
- **Automatic policy self-modification.** Review every promoted rule and keep a failing fixture; [spec overlays can remove steps][spec-overlay] and [Allstar can change settings][allstar-policy].
- **A new generic gates.sh or blanket ban on editing all existing tests.** Opinion on fit: the former duplicates `ci/check.sh`; the latter blocks legitimate guard maintenance. Protect policy interpretation and review test changes instead.
- **SBOM/provenance badges as a substitute for verification.** Bind and verify actual subjects using the [documented provenance pattern][scorecard-provenance]; state coverage and unknowns.
- **Blanket human approval for every stage.** Opinion on UX: preserve the architecture's specific production/restore/settings/decision gates. A [review-plan stage][spec-workflow] can be automated read-only analysis; it is not always a new human interruption.

## Challenges to existing decisions

These are operator decisions only. No recommendation assumes either challenge is accepted.

1. **Release asset repair permits replacement.** The existing `release.yml` uses replacement uploads and its tests explicitly support repair. Tag protection binds Git refs, not release-asset bytes. A05 can bind each resulting digest without changing repair policy, but consumers may need an append-only replacement/evidence history or a ban on replacing complete assets. The source comparison is [provenance verification by subject][scorecard-provenance]. Evidence of this repository's behavior is `.github/workflows/release.yml`, “Attach the kit archive and checksum”, and `tools/tests/test_release_workflow.py` under the host component. Recommended decision: retain repair initially, require matching new evidence and make any digest replacement visible; separately decide whether immutable published assets are needed.
2. **Manual Owner authorization costs one intervention per release.** WP6 decision 4 deliberately chooses it; [safe-output authorization][aw-auth] shows a possible later controller pattern, not authority to remove that step now. Recommended decision: keep the manual release step through the first deployment and measure friction before designing a controller in a new work package. No new stored credential or environment-only federation is an acceptable shortcut.

The fixed-source restriction already has issue 22; it is planned follow-up, not a new architectural challenge. Enterprise reviewer requirements, separate trust custody, exact refs, operator production approvals and current protection rules are not challenged here.

## Assumptions and open questions

- Source inspection, not a running-system audit: no external tests executed; no Azure/GitHub settings changed; no live enforcement assumed. The local full CI suite was not run for this research-only change.
- Live release acceptance belongs to the existing packages. Nothing here marks an Open ADR probe complete.
- The generic factory profile describes desired SDLC contracts; executing it requires a separately reviewed feature. Keep its scope small enough for a standard-library validator.
- Confirm how the existing CI will authenticate A01 receipts without allowing PR code to forge the producer. A trusted job/run/artifact lookup is required; hashes in an agent report are insufficient.
- Confirm which release consumers need SBOMs, their format and actual package/image coverage before choosing tooling. Do not infer a SLSA level from adding a file.
- Which optional adopter review arrangement should the final instance template document? Respect ADR decision 11 and its gate-verified mechanical carve-out; do not impose an organization-specific reviewer service.
- Confirm whether release asset digest history is required before making A05 evidence mandatory for repairs.
- The ADR's stale opening implementation-status paragraphs should be reconciled in WP9; this is documentation upkeep, not evidence against its binding design decisions.
- References identify exact public repositories, including owner identifiers needed to locate source. No author biographies, personal contacts, private configuration or source code are reproduced.

## Licences and inspected commits

Licence conclusions come from the file at the inspected commit, not API licence labels. All adoption is pattern-only in this research; no source was copied. Unknown, AGPL/GPL and restricted documentation/specification material are explicitly **pattern-only, do not copy**. A missing licence file has no invented permalink. See the source registry for the inspection scope and any missing-file result.

| Repository | Inspected SHA | Licence / handling | Licence file |
| --- | --- | --- | --- |
| warpdotdev/warp-factory-examples | `76f0f06f59a3c3d5fc29eb7699fe281073fa58c1` | MIT | [inspected file](https://github.com/warpdotdev/warp-factory-examples/blob/76f0f06f59a3c3d5fc29eb7699fe281073fa58c1/LICENSE#L1-L10) |
| warpdotdev/oz-agent-worker | `3ec3cf54a2ce3f41278d464d3509911b9dfbfd86` | MIT | [inspected file](https://github.com/warpdotdev/oz-agent-worker/blob/3ec3cf54a2ce3f41278d464d3509911b9dfbfd86/LICENSE#L1-L22) |
| addyosmani/factory | `8af116567166a0a16588b7ab1b9934ece0b775bc` | MIT | [inspected file](https://github.com/addyosmani/factory/blob/8af116567166a0a16588b7ab1b9934ece0b775bc/LICENSE#L1-L22) |
| vercel-labs/eve-software-factory-template | `2e26691237c1e14fcb714fa34ab1dcc0b8de88f6` | MIT | [inspected file](https://github.com/vercel-labs/eve-software-factory-template/blob/2e26691237c1e14fcb714fa34ab1dcc0b8de88f6/LICENSE#L1-L9) |
| render-examples/software-factory | `21ce19613d86cb82ebf53a6e2b43ca6f39a25275` | MIT | [inspected file](https://github.com/render-examples/software-factory/blob/21ce19613d86cb82ebf53a6e2b43ca6f39a25275/LICENSE#L1-L22) |
| render-examples/pydantic-software-factory | `813d63b490b97aedd4ce9215c933c5cf70e878c6` | MIT | [inspected file](https://github.com/render-examples/pydantic-software-factory/blob/813d63b490b97aedd4ce9215c933c5cf70e878c6/LICENSE#L1-L22) |
| mattpocock/sandcastle | `9ba134ec1218c5dbeb8afd751bbeba5bee9e989d` | MIT | [inspected file](https://github.com/mattpocock/sandcastle/blob/9ba134ec1218c5dbeb8afd751bbeba5bee9e989d/LICENSE#L1-L22) |
| mitkox/esf | `7d27f841c26f3910dbe91ee07ca073e814f5f561` | MIT | [inspected file](https://github.com/mitkox/esf/blob/7d27f841c26f3910dbe91ee07ca073e814f5f561/LICENSE#L1-L23) |
| mastra-ai/softwarefactory-template | `71e78b38d51624160c66377e3c7e1bcf52c8ceca` | UNKNOWN; pattern-only, do not copy | UNVERIFIED; no root licence file found |
| mastra-ai/template-factory | `82499d26dedc5da5ba32b8ee6ee0b1d340212cb0` | UNKNOWN; pattern-only, do not copy | UNVERIFIED; no root licence file found |
| Agent-Field/codeaf | `e1b0c7ca941c02a275d7ac59ca5f1a128eb14545` | Apache-2.0 | [inspected file](https://github.com/Agent-Field/codeaf/blob/e1b0c7ca941c02a275d7ac59ca5f1a128eb14545/LICENSE#L1-L202) |
| github/spec-kit | `f2010547121b3351e4923fe467205079e4593a32` | MIT | [inspected file](https://github.com/github/spec-kit/blob/f2010547121b3351e4923fe467205079e4593a32/LICENSE#L1-L22) |
| anthropics/claude-code-action | `4411a9e9b0283becf4b924f7bce360fd7756c78c` | MIT | [inspected file](https://github.com/anthropics/claude-code-action/blob/4411a9e9b0283becf4b924f7bce360fd7756c78c/LICENSE#L1-L21) |
| openai/codex-action | `4aac6da4b686168e147798ca841cf64ff0f027b8` | Apache-2.0 | [inspected file](https://github.com/openai/codex-action/blob/4aac6da4b686168e147798ca841cf64ff0f027b8/LICENSE#L1-L202) |
| agentsmd/agents.md | `d001185d792eb6402a58e4cbef1c228b309ec25d` | MIT | [inspected file](https://github.com/agentsmd/agents.md/blob/d001185d792eb6402a58e4cbef1c228b309ec25d/LICENSE#L1-L22) |
| ossf/scorecard | `4c48271472229429091d1e65621856a377c13982` | Apache-2.0 | [inspected file](https://github.com/ossf/scorecard/blob/4c48271472229429091d1e65621856a377c13982/LICENSE#L1-L202) |
| slsa-framework/slsa | `b2d82a4ee232f7a85d7311bcfe54cfa3ccdd500c` | Community Specification License 1.0; licence text CC-BY-4.0; pattern-only, do not copy | [inspected file](https://github.com/slsa-framework/slsa/blob/b2d82a4ee232f7a85d7311bcfe54cfa3ccdd500c/LICENSE.md#L1-L100) |
| ossf/allstar | `9e77102569fbc1ddc6a71687267ab26a1bd3044f` | Apache-2.0 | [inspected file](https://github.com/ossf/allstar/blob/9e77102569fbc1ddc6a71687267ab26a1bd3044f/LICENSE#L1-L202) |
| Agent-Field/agentfield | `1d83dbb9ec886db99a0401f6d6ce67f594f2c4ea` | Apache-2.0 | [inspected file](https://github.com/Agent-Field/agentfield/blob/1d83dbb9ec886db99a0401f6d6ce67f594f2c4ea/LICENSE#L1-L202) |
| open-inspect/background-agents | `e51e6b648e6943bee03f8cb34cc07f69c71ba375` | MIT | [inspected file](https://github.com/open-inspect/background-agents/blob/e51e6b648e6943bee03f8cb34cc07f69c71ba375/LICENSE#L1-L22) |
| DeepSoftwareAnalytics/swe-factory | `760b1758c04ba61885972fe8f635c9db3b2c3232` | Custom noncommercial AGPL-3.0 / commercial terms; pattern-only, do not copy | [inspected file](https://github.com/DeepSoftwareAnalytics/swe-factory/blob/760b1758c04ba61885972fe8f635c9db3b2c3232/LICENSE#L1-L13) |
| FlorianBruniaux/claude-code-ultimate-guide | `71b37871e142dd4e3ef618fce5f4a386938e8a58` | CC-BY-SA-4.0; pattern-only, do not copy | [inspected file](https://github.com/FlorianBruniaux/claude-code-ultimate-guide/blob/71b37871e142dd4e3ef618fce5f4a386938e8a58/LICENSE#L1-L428) |
| github/gh-aw | `1a0c687fc1606ee89406ef41f3ff0f729b2bad77` | MIT | [inspected file](https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/LICENSE#L1-L22) |

## Draft issues — do not create

These are reviewable issue bodies, not permission to implement them. A02 extends the existing WP6 issue rather than creating duplicate work.

### A01 draft

**Title:** Bind agent gate evidence to trusted runs and test false-success outcomes

**Body:** Existing component CI is the authority. Before consuming agent reports, define the A01 gate-result contract and trusted producer lookup. Add the negative corpus for required-gate omission, zero tests, infrastructure failures, wrong subjects and forged receipts. Keep `ci/check.sh` as the only check entry point. Evidence: [ESF gate tests][esf-gate-tests] and [unclassified proof defect][factory-proof]. New issue under issue 23; link WP6 integration.

**Acceptance:** All A01 criteria, including exact required-set coverage, classified baseline/fixed proof, producer authentication and no external-code execution. Done evidence includes fixture results and a reviewed consumer design; a JSON schema alone is insufficient.

### A02 draft — append to issue 7 planning

**Title:** Test the WP6 handoff manifest and trusted-effect boundary

**Body:** Encode decisions 1–13 in the handoff, login, merge-gate and monitor acceptance matrix. The manifest carries one target's exact four caller refs and no authority or commands. The separately authenticated tool proposes the PR; the gate verifies it; the Owner authorizes refs. Evidence: [request/effect split][aw-safe] and [negative authorization tests][aw-auth-tests]. Retain issue 21 rollout dependencies.

**Acceptance:** All A02 criteria plus existing WP6 live probes. Include hostile text, replay, wrong target, missing caller, added ops job, gate outage/latch, unavailable host agent and uncompleted authorization fixtures. No claim of deployment readiness from mocked tests alone.

### A03 draft

**Title:** Add an offline validated factory profile without another executor

**Body:** Define a small closed JSON profile for modules, roles, prompts, typed stage handoffs and required gates. Validate references and policy floors in existing CI. The profile describes current availability and confers no execution or credentials. Evidence: [versioned factory root][warp-root], [compiler separation][aw-compile] and [provider registry][harness-selection]. New issue under issue 23; WP9 documents it.

**Acceptance:** All A03 criteria. Negative fixtures cover cycles, mutable refs, unknown fields and paths, and attempted removal of verify/review/operator requirements. Planned stages cannot run. This is not a new blocker on the deployment release.

### A04 draft — coordinate issues 9 and 22

**Title:** Complete the adopter template with a restrictive target charter

**Body:** Finish WP8 adoption using the existing bootstrap and a target contract that can narrow product policy. Provide thin release-pinned callers, module-input documentation and a canonical AGENTS.md pointer. Follow issue 22 for configurable source handling after the WP6 fixed-source baseline. Evidence: [charter][factory-charter] and [instruction convention][agent-convention].

**Acceptance:** All A04 criteria, including the clean adopter fixture, every app selection, default-deny invalid contracts, immutable workflow references, private-only deployment IDs and source/receipt consistency. No duplicate bootstrap and no downgrade of required approvals.

### A05 draft

**Title:** Bind kit releases and repairs to verified producer evidence

**Body:** Extend WP11 release construction with subject-bound provenance and a clearly scoped dependency inventory. Preserve release-please and existing repair support pending the operator's immutable-assets decision. Evidence: [provenance verification procedure][scorecard-provenance]. Depend on issue 21 for tag protection; add no stored cloud secret.

**Acceptance:** All A05 criteria. Both new releases and repairs pass a consumer fixture; wrong bytes/source/builder and stale evidence fail. Inventory coverage is explicit and no SLSA level is asserted.

### A06 draft

**Title:** Trace work-package acceptance to one-PR tasks and verification

**Body:** Add lightweight issue/planning templates and a checker that maps acceptance IDs to tasks, paths, dependencies, risk and verification. Keep ADR/issue decisions authoritative and preserve required tests. Evidence: [independent story acceptance][spec-stories], [plan gate][spec-plan] and [task identity][spec-tasks]. New issue under issue 23, documented in WP9.

**Acceptance:** All A06 criteria. Omitted criterion, orphan task, cycle and false risk downgrade fixtures fail. A WP6 example explicitly retains the relevant decisions and distinguishes offline from live evidence. No mandatory operator touch for routine plan generation.

## Evidence references

The machine-readable companion is [factory-sources.json](factory-sources.json). It records 23 repositories, eight deep reads, verified/refuted/unverified dossier checks and actual licence links. These immutable links are the evidence; search excerpts and issue reports were leads only.

[aw-compile]: https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/pkg/workflow/compiler.go#L50-L80
[warp-root]: https://github.com/warpdotdev/warp-factory-examples/blob/76f0f06f59a3c3d5fc29eb7699fe281073fa58c1/examples/02-sdlc-issue-to-pr/factory.yaml#L1-L22
[harness-interface]: https://github.com/Agent-Field/agentfield/blob/1d83dbb9ec886db99a0401f6d6ce67f594f2c4ea/sdk/python/agentfield/harness/providers/_base.py#L1-L11
[factory-charter]: https://github.com/addyosmani/factory/blob/8af116567166a0a16588b7ab1b9934ece0b775bc/template/docs/factory/CHARTER.md#L18-L59
[esf-gates]: https://github.com/mitkox/esf/blob/7d27f841c26f3910dbe91ee07ca073e814f5f561/internal/verification/profile.go#L25-L47
[factory-proof]: https://github.com/addyosmani/factory/blob/8af116567166a0a16588b7ab1b9934ece0b775bc/template/.factory/scripts/prove-test.sh#L91-L107
[eve-packet]: https://github.com/vercel-labs/eve-software-factory-template/blob/2e26691237c1e14fcb714fa34ab1dcc0b8de88f6/agent/tools/run_reviewer.ts#L18-L40
[eve-models]: https://github.com/vercel-labs/eve-software-factory-template/blob/2e26691237c1e14fcb714fa34ab1dcc0b8de88f6/agent/lib/models.ts#L5-L13
[aw-safe]: https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/docs/src/content/docs/reference/safe-outputs.md#L8-L32
[aw-auth-tests]: https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/actions/setup/js/safe_output_authorization.test.cjs#L340-L411
[render-egress]: https://github.com/render-examples/software-factory/blob/21ce19613d86cb82ebf53a6e2b43ca6f39a25275/app/sandbox/egress.ts#L10-L31
[esf-cleanup]: https://github.com/mitkox/esf/blob/7d27f841c26f3910dbe91ee07ca073e814f5f561/internal/factory/workflow.go#L1112-L1165
[warp-scorer]: https://github.com/warpdotdev/warp-factory-examples/blob/76f0f06f59a3c3d5fc29eb7699fe281073fa58c1/examples/02-sdlc-issue-to-pr/scorers/task-compliance/scorer.md#L1-L25
[scorecard-provenance]: https://github.com/ossf/scorecard/blob/4c48271472229429091d1e65621856a377c13982/README.md#L246-L254
[slsa-purpose]: https://github.com/slsa-framework/slsa/blob/b2d82a4ee232f7a85d7311bcfe54cfa3ccdd500c/README.md#L1-L5
[spec-stories]: https://github.com/github/spec-kit/blob/f2010547121b3351e4923fe467205079e4593a32/templates/spec-template.md#L11-L37
[spec-workflow]: https://github.com/github/spec-kit/blob/f2010547121b3351e4923fe467205079e4593a32/workflows/speckit/workflow.yml#L43-L80
[harness-selection]: https://github.com/Agent-Field/agentfield/blob/1d83dbb9ec886db99a0401f6d6ce67f594f2c4ea/sdk/python/agentfield/harness/providers/_factory.py#L58-L89
[factory-stop]: https://github.com/addyosmani/factory/blob/8af116567166a0a16588b7ab1b9934ece0b775bc/template/docs/factory/CHARTER.md#L141-L156
[esf-gate-tests]: https://github.com/mitkox/esf/blob/7d27f841c26f3910dbe91ee07ca073e814f5f561/internal/verification/run_test.go#L91-L134
[factory-proof-tests]: https://github.com/addyosmani/factory/blob/8af116567166a0a16588b7ab1b9934ece0b775bc/tests/test-proof.sh#L23-L35
[aw-auth]: https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/actions/setup/js/safe_output_authorization.cjs#L381-L393
[aw-auth-boundary]: https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/actions/setup/js/safe_output_authorization.cjs#L433-L498
[aw-defaults]: https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/actions/setup/js/safe_output_validator.cjs#L13-L24
[warp-validator]: https://github.com/warpdotdev/warp-factory-examples/blob/76f0f06f59a3c3d5fc29eb7699fe281073fa58c1/scripts/validate_factory_files.py#L9-L32
[agent-convention]: https://github.com/agentsmd/agents.md/blob/d001185d792eb6402a58e4cbef1c228b309ec25d/README.md#L5-L8
[spec-plan]: https://github.com/github/spec-kit/blob/f2010547121b3351e4923fe467205079e4593a32/templates/plan-template.md#L39-L56
[spec-tasks]: https://github.com/github/spec-kit/blob/f2010547121b3351e4923fe467205079e4593a32/templates/tasks-template.md#L12-L20
[eve-injection]: https://github.com/vercel-labs/eve-software-factory-template/blob/2e26691237c1e14fcb714fa34ab1dcc0b8de88f6/evals/safety/prompt-injection.eval.ts#L10-L23
[scorecard-checks]: https://github.com/ossf/scorecard/blob/4c48271472229429091d1e65621856a377c13982/README.md#L313-L330
[allstar-policy]: https://github.com/ossf/allstar/blob/9e77102569fbc1ddc6a71687267ab26a1bd3044f/README.md#L62-L71
[warp-validation-ci]: https://github.com/warpdotdev/warp-factory-examples/blob/76f0f06f59a3c3d5fc29eb7699fe281073fa58c1/.github/workflows/validate.yml#L18-L59
[warp-tests]: https://github.com/warpdotdev/warp-factory-examples/blob/76f0f06f59a3c3d5fc29eb7699fe281073fa58c1/scripts/test_check_conventions.py#L70-L85
[factory-required]: https://github.com/addyosmani/factory/blob/8af116567166a0a16588b7ab1b9934ece0b775bc/template/.claude/scripts/gates.sh#L35-L90
[factory-gate-tests]: https://github.com/addyosmani/factory/blob/8af116567166a0a16588b7ab1b9934ece0b775bc/tests/test-gates.sh#L26-L52
[factory-trigger]: https://github.com/addyosmani/factory/blob/8af116567166a0a16588b7ab1b9934ece0b775bc/ROUTINES.md#L126-L150
[factory-gate-gap]: https://github.com/addyosmani/factory/blob/8af116567166a0a16588b7ab1b9934ece0b775bc/template/.claude/scripts/gates.sh#L153-L172
[factory-verdict]: https://github.com/addyosmani/factory/blob/8af116567166a0a16588b7ab1b9934ece0b775bc/template/.claude/scripts/gates.sh#L219-L242
[eve-egress-tests]: https://github.com/vercel-labs/eve-software-factory-template/blob/2e26691237c1e14fcb714fa34ab1dcc0b8de88f6/tests/github/egress.test.ts#L33-L65
[render-verify]: https://github.com/render-examples/software-factory/blob/21ce19613d86cb82ebf53a6e2b43ca6f39a25275/app/workflows/run-verify.ts#L13-L25
[render-publish]: https://github.com/render-examples/software-factory/blob/21ce19613d86cb82ebf53a6e2b43ca6f39a25275/app/changeset/index.ts#L140-L168
[render-publish-tests]: https://github.com/render-examples/software-factory/blob/21ce19613d86cb82ebf53a6e2b43ca6f39a25275/tests/publish.test.ts#L393-L425
[render-model-key-tests]: https://github.com/render-examples/software-factory/blob/21ce19613d86cb82ebf53a6e2b43ca6f39a25275/tests/runner.test.ts#L136-L155
[render-auth]: https://github.com/render-examples/software-factory/blob/21ce19613d86cb82ebf53a6e2b43ca6f39a25275/app/github/auth.ts#L56-L85
[esf-validation]: https://github.com/mitkox/esf/blob/7d27f841c26f3910dbe91ee07ca073e814f5f561/internal/verification/profile.go#L74-L110
[esf-security-tests]: https://github.com/mitkox/esf/blob/7d27f841c26f3910dbe91ee07ca073e814f5f561/internal/factory/hardening_workflow_test.go#L97-L126
[esf-egress-tests]: https://github.com/mitkox/esf/blob/7d27f841c26f3910dbe91ee07ca073e814f5f561/internal/factory/hardening_workflow_test.go#L185-L230
[esf-run]: https://github.com/mitkox/esf/blob/7d27f841c26f3910dbe91ee07ca073e814f5f561/internal/verification/run.go#L125-L170
[esf-persist]: https://github.com/mitkox/esf/blob/7d27f841c26f3910dbe91ee07ca073e814f5f561/internal/factory/workflow.go#L216-L230
[harness-tests]: https://github.com/Agent-Field/agentfield/blob/1d83dbb9ec886db99a0401f6d6ce67f594f2c4ea/sdk/python/tests/test_harness_factory.py#L95-L110
[harness-codex]: https://github.com/Agent-Field/agentfield/blob/1d83dbb9ec886db99a0401f6d6ce67f594f2c4ea/sdk/python/agentfield/harness/providers/codex.py#L27-L74
[aw-sandbox]: https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/docs/src/content/docs/reference/sandbox.md#L34-L72
[spec-overlay]: https://github.com/github/spec-kit/blob/f2010547121b3351e4923fe467205079e4593a32/src/specify_cli/workflows/overlay/schema.py#L22-L39
[spec-overlay-tests]: https://github.com/github/spec-kit/blob/f2010547121b3351e4923fe467205079e4593a32/tests/workflows/test_overlay_schema.py#L271-L326
[oz-skim]: https://github.com/warpdotdev/oz-agent-worker/blob/3ec3cf54a2ce3f41278d464d3509911b9dfbfd86/README.md#L9-L33
[pydantic-skim]: https://github.com/render-examples/pydantic-software-factory/blob/813d63b490b97aedd4ce9215c933c5cf70e878c6/README.md#L1-L24
[sandcastle-skim]: https://github.com/mattpocock/sandcastle/blob/9ba134ec1218c5dbeb8afd751bbeba5bee9e989d/README.md#L1-L47
[mastra-old-skim]: https://github.com/mastra-ai/softwarefactory-template/blob/71e78b38d51624160c66377e3c7e1bcf52c8ceca/README.md#L3-L62
[mastra-new-skim]: https://github.com/mastra-ai/template-factory/blob/82499d26dedc5da5ba32b8ee6ee0b1d340212cb0/README.md#L3-L13
[codeaf-skim]: https://github.com/Agent-Field/codeaf/blob/e1b0c7ca941c02a275d7ac59ca5f1a128eb14545/README.md#L26-L40
[inspect-skim]: https://github.com/open-inspect/background-agents/blob/e51e6b648e6943bee03f8cb34cc07f69c71ba375/README.md#L277-L316
[swe-skim]: https://github.com/DeepSoftwareAnalytics/swe-factory/blob/760b1758c04ba61885972fe8f635c9db3b2c3232/README.md#L25-L28
[guide-layers]: https://github.com/FlorianBruniaux/claude-code-ultimate-guide/blob/71b37871e142dd4e3ef618fce5f4a386938e8a58/guide/workflows/agentic-software-factories.md#L17-L33
[claude-action-skim]: https://github.com/anthropics/claude-code-action/blob/4411a9e9b0283becf4b924f7bce360fd7756c78c/README.md#L8-L14
[codex-action-skim]: https://github.com/openai/codex-action/blob/4aac6da4b686168e147798ca841cf64ff0f027b8/README.md#L27-L88
[allstar-hosting]: https://github.com/ossf/allstar/blob/9e77102569fbc1ddc6a71687267ab26a1bd3044f/README.md#L6-L15
[render-flow]: https://github.com/render-examples/software-factory/blob/21ce19613d86cb82ebf53a6e2b43ca6f39a25275/app/workflows/spec-to-pr/index.ts#L67-L100
