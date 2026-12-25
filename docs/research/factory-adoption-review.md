# Factory adoption plan: adversarial review

Review date: 2026-11-29. Reviewed files: [factory-adoption-plan.md](factory-adoption-plan.md) and
[factory-sources.json](factory-sources.json), against product baseline `27def4e21220b718e18c0b5cd407a9d43c684ed0`.
The reviewer is from a different model family than the plan's author. The review is read-only: no external code was
run, and no issue, PR, comment or setting was created or changed.

Later decision, 2026-12-24: [ADR 0002](../adr/0002-change-risk-tiers.md#decision-6-evidence-is-a-ci-artifact) reopens A01, A03 and A04 item 2.
The verdicts below are unchanged.

## Method

- **Ground truth.** [ADR 0001](../adr/0001-azure-deployment.md) (decisions, repository layout, upgrades and
  handoff, risks), operator decisions 1–13 in the issue 7 comments, open issues 9, 10, 11, 12, 21, 22 and 23, and this
  worktree's code: `ci/check.sh`, `package.json`, `.github/workflows/release.yml`,
  `hosting/paperclip-hermes/tools/tests/test_review_regressions.py`, the `review-audit.md` files and the tracked-file
  list.
- **External evidence.** Three parallel read-only checkers fetched every cited permalink at its pinned SHA through
  the GitHub API or raw URLs, quoted the cited lines and tried to refute each claim. They also checked ten licence
  files. Every cited file exists at its SHA. Most claims hold. The exceptions are in section b.
- **Ledger sample.** Five claims marked `verified` in the sources file were re-checked and confirmed:
  - the Warp CI treats validator exit 2 as a failure after one retry;
  - the shell `prove-test.sh` accepts any nonzero exit;
  - ESF cleanup makes up to eight attempts in a disconnected context;
  - Render publication refuses symlinks and workflow-file changes;
  - ESF keeps managed provider credentials on the worker and injects them through network policy.
- **Own checks.**
  - Python 3.13 `unittest discover` exits 5 with "NO TESTS RAN". The unittest documentation dates that exit code to
    3.12, and CI pins Python 3.11. Measured locally on 3.11, an empty discovery prints "Ran 0 tests" and "OK" and
    exits 0 (see M1).
  - GitHub [immutable releases](https://docs.github.com/en/code-security/concepts/supply-chain-security/immutable-releases)
    have been generally available since
    [2025-10-28](https://github.blog/changelog/2025-10-28-immutable-releases-are-now-generally-available/). Once a
    release is published, no asset can be added, replaced or deleted.

## a) Verdicts

| Id | Title | Verdict |
| --- | --- | --- |
| A01 | Bind agent evidence to trusted gate execution | **REJECT (defer)** |
| A02 | Make WP6 handoffs a tested trusted-output boundary | **ACCEPT WITH CHANGES**, P0 |
| A03 | Validate a minimal factory stage/profile contract | **NEEDS OPERATOR** |
| A04 | Publish a target charter and complete the adopter contract | **ACCEPT WITH CHANGES**, P1 |
| A05 | Add consumer-verifiable release evidence | **ACCEPT WITH CHANGES**, downgraded to P2 |
| A06 | Make work-package acceptance traceable to tasks and PRs | **REJECT** |
| A07 | Add advisory evals and a failure-to-fixture index | **REJECT** |
| A08 | Report repository-policy drift without new settings authority | **ACCEPT WITH CHANGES**, P2 |
| Challenge 1 | Release asset repair permits replacement | **NEEDS OPERATOR** |
| Challenge 2 | Manual Owner authorization per release | **No change**: decision 4 already settles it |

### A01: REJECT (defer until a consumer exists)

- **No consumer.** No workflow in the product, built or planned, consumes gate results that an agent reports.
  - CI results are GitHub check runs on the head SHA, produced by `ci/check.sh` in a trusted job.
  - WP6 decision 2 has the merge gate verify bump PRs itself. Required workflows (ADR decision 1, risk 11) bind it to
    the reviewed base.
  - The plan says A01 is for "future agents".
- **Its core is unresolved.** The plan's own open question ("Confirm how the existing CI will authenticate A01
  receipts") is A01's core. Without that, the schema plus validator is M+ effort with no security effect. The plan
  concedes the point: "Schema validity alone never authenticates an agent-written artifact."
- **It imports a new policy.** The red/green proof rule ("the only accepted red/green proof") is not a rule of this
  repository.
- **What to keep.** The one cheap, real piece is a guard against a gate that silently runs nothing. It becomes M1.
- **Reopen** when a design that consumes agent-produced evidence is under review.

### A02: ACCEPT WITH CHANGES (P0, append to issue 7; no new issue)

The direction matches decisions 3, 4 and 8–13, and the plan already says not to duplicate issue 7. These changes
apply:

1. **Keep only the delta.** Most of A02's acceptance list restates what issue 7 already requires:
   - the ops-identity acceptance in the first comment ("a test release that adds an `ops` job cannot obtain an
     `id-sf-ops` token");
   - the host-agent prerequisite (decision 8);
   - the latch and its Owner-only clear (decisions 9–11);
   - the manual Owner step (decision 4).

   The new items are:
   - hostile-text fixtures: issue, PR, comment and manifest text must never become commands, paths or scopes;
   - replay and head-mismatch fixtures;
   - a closed, deterministic manifest format: a fixed key set and a canonical serialization, so the same inputs give
     the same bytes;
   - emit, PR and authorize as distinct states, with retries that cannot finalize twice.
2. **Drop the new `factory/schemas/` tree.** The ADR layout keeps component tools under
   `hosting/paperclip-hermes/tools/`. Put the manifest contract in `sf-handoff.py`, and its tests in the existing
   `tools/tests/` suite that `ci/check.sh` already runs. A separate JSON Schema file adds a second definition that can
   drift.
3. **Fix the evidence citation.** The cited gh-aw test range is not replay evidence (section b).

The safety review found nothing to flag: no token is broadened, no stored secret is added, and the Owner step stays.

### A03: NEEDS OPERATOR

- **Question:** should the product carry a declarative SDLC stage profile (schema, sample profile and validator)
  before any executor or second component consumes it?
- **Recommended answer: no, defer.**
  - The plan says the profile "confers no execution" and is "not a new blocker". Its own definition of P0 is "a
    prerequisite before adding the affected unattended feature", and no such feature is planned, so labelling it P0
    is inconsistent.
  - A description that nothing executes or checks against real workflows drifts. Its main claimed invariant, that no
    composition can remove verify or review, protects nothing while nothing composes.
  - Revisit when the second component, or an executor design, starts. Meanwhile WP9 (issue 10) can document the
    stages in prose.
- **If the operator wants it now:** ACCEPT WITH CHANGES. Keep it under `hosting/paperclip-hermes/tools/`, with no new
  top-level `factory/`. Add a drift check that every stage marked available names a workflow file that exists under
  `.github/workflows/`. Make it P2.

### A04: ACCEPT WITH CHANGES (P1, issue 9 / WP8)

1. **Keep** a short `templates/instance/AGENTS.md` that points agents at the instance's checks, the release-pinned
   callers and the public contracts, and says it is guidance, not policy. The cost is low, and no such file exists
   today.
2. **Drop** `repository-contract.json` with `tier`, `protected_paths`, `allowed_change_classes` and `maximum_effect`.
   - Protection already lives in CODEOWNERS (ADR layout: the operator owns `.github/**`, `config/**` and `ph-*.yml`),
     in the instance ruleset payload and in the required environment reviewers (ADR decision 1).
   - A second, JSON policy source invites drift, and an adopter might trust it over the enforced settings. The
     plan's own caveat says "none of them is a security boundary by itself".
3. **Do not add schema acceptance.** WP8's acceptance already has "the JSON schema validates the example
   `instance.tfvars.json` and `targets/*.json`". A04's fixture-adopter and missing-field criteria fold into that work.
4. **Issue 22 is untouched,** as the plan already says.

### A05: ACCEPT WITH CHANGES (P2, issue 11 / WP11)

- **Why P2.**
  - The value is lower than the plan states. Hosts never consume the tarball. The kit on a VM is always the
    `job_workflow_sha` of the approved `ph-deploy` run (ADR "Repository layout": "There is no `kit_ref`"). The host
    agent fetches it from the git source URL (issue 22).
  - The archive is not yet reproducible. `release.yml` runs `git archive … HEAD:hosting/paperclip-hermes/kit | gzip -n`,
    and `HEAD:<path>` names a tree object, so git stamps every tar entry with the current time; `gzip -n` does not
    change that. A rebuild therefore gives a different digest. Making it reproducible needs a fixed entry time (for
    example `git archive --mtime=<tagged commit time>`) in the release workflow, after which a consumer can rebuild
    and compare.
- **Changes.**
  1. Use GitHub's native [artifact attestation action](https://github.com/actions/attest-build-provenance), pinned by
     SHA. It produces signed in-toto SLSA provenance for the archive's digest. Drop the bespoke
     `release-evidence.v1.json` schema and the custom consumer: consumers run `gh attestation verify <file> --repo
     <owner>/<repo> --signer-workflow <owner>/<repo>/.github/workflows/release.yml --source-ref refs/heads/main
     --source-digest <commit the tag points to>`. `--repo` alone does not pin the builder or the revision.
     `release.yml` runs on pushes to `main`, and the OIDC `ref` claim is the triggering ref, not the tag a later step
     checks out, so the source ref is `refs/heads/main`. The commit binding comes from `--source-digest`, which
     checks the run's commit; the attestation job therefore runs only in the release-created run (not in a dispatch
     repair). That run's triggering commit is not always the tagged one: if creating a release fails, a later push
     can make release-please create it for the earlier release PR at that PR's merge commit. So before attesting,
     the job requires the tag's commit to equal `github.sha`, and fails otherwise; the recovery for a mismatch is to
     leave that release unattested (still a draft) and cut a new patch release. That command, with its negative
     cases, is the testable acceptance.
  2. **Control:** this needs `id-token: write` and `attestations: write`. Today the `release` job holds
     `contents: write` and the release-please machine-user token in one job. Put the attestation step in a separate
     job that `needs:` the asset job, with only those two permissions and `contents: read`, so the release token
     never shares a job with an OIDC token.
  3. Defer the SBOM until a consumer asks. The plan already marks it as opinion.

### A06: REJECT

- **It duplicates what exists.** Every work-package issue (9, 10, 11, 21, 22) already carries a header block, scope,
  dependencies and an acceptance list. The tracker (issue 12) holds the dependency table.
- **It drifts and costs too much.** A per-package `tasks.json`, a schema and a checker would be a second copy of the
  issue text, and they would drift. At one operator, a reviewer reading the issue is cheaper than S–M of tooling plus
  upkeep.
- **What is left is adopted elsewhere.** The plan's useful point, not copying Spec Kit's "tests are optional" default,
  needs no adoption work.

### A07: REJECT

- **The deterministic half already exists.** Review findings become named regressions
  (`hosting/paperclip-hermes/tools/tests/test_review_regressions.py`, "Adversarial regressions for PR 18 review"),
  backed by `bootstrap/review-audit.md`, `terraform/review-audit.md` and `docs/wp3-recovery-audit.md`.
- **The model-scored half has no consumer.** The plan says it cannot gate anything.
- Revisit together with A01 if an agent executor appears.

### A08: ACCEPT WITH CHANGES (P2, fold into issue 21)

- **Why the original weakens a control.** A scheduled report would need a token that can read org rulesets, which
  is an org-administration read. That is broader than any workflow token today.
- **It partly duplicates WP6.** The WP6 monitor already detects a missing org merge gate and sets the latch
  (decisions 9–10).
- **Change:** add a read-only `sf-bootstrap.sh rulesets --check` mode to the issue 21 work. It reuses the same
  render-and-compare readback as `--apply` and is run by the operator with their own login. Its acceptance:
  - it makes no POST, PUT, PATCH or DELETE (a test asserts the HTTP methods);
  - a disabled template reports `disabled`, not active;
  - an unreadable payload reports `unreadable`, not compliant;
  - the required-workflow comparison uses repository, path and SHA, not check names.

### Challenge 1: NEEDS OPERATOR

- **Question:** should v0.1.0 (WP11) ship with immutable releases enabled?
- **Recommended answer: yes, with draft-then-publish.**
  - Immutable releases lock the tag and assets on publication. That closes the replacement gap the plan names
    without A05's digest-history machinery.
  - The trade-off: `gh release upload --clobber` after publication stops working, and so does today's dispatch
    repair of an existing release.
  - So release-please must create the release as a draft (`"draft": true` in `release-please-config.json`). GitHub
    does not create a draft release's tag until publication, and the asset job builds from the tag, so the tag must
    exist first. release-please's `"force-tag-creation": true` does this, but the pinned action (v4.4.0) bundles a
    release-please that the PR review reports does not read that setting. So either bump the action to a version
    whose bundled release-please supports it (and test that the tag exists after the run), or add an explicit step
    that creates the tag at the release commit before the asset job. The workflow then builds from that tag,
    attaches the archive and checksum, and publishes. Repair is allowed only while the release is a draft.
  - `test_release_workflow.py` changes to match. This changes reviewed release behaviour, so it is the operator's
    call.

## b) Citation problems found

| Claim in the plan | Permalink | What the source actually says |
| --- | --- | --- |
| "negative authorization tests" for replay and binding (A02, A02 draft; also used for hostile/replay fixtures) | [aw-auth-tests L340–411](https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/actions/setup/js/safe_output_authorization.test.cjs#L340-L411) | These lines test fail-closed configuration (insecure endpoints, missing environment, a fail-open option). The binding-mismatch and replay tests are elsewhere: [L431–434](https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/actions/setup/js/safe_output_authorization.test.cjs#L431-L434), [L499](https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/actions/setup/js/safe_output_authorization.test.cjs#L499), [L620](https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/actions/setup/js/safe_output_authorization.test.cjs#L620) |
| "Authorization can be unconfigured" (a permissive path) | [aw-auth-boundary L433–498](https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/actions/setup/js/safe_output_authorization.cjs#L433-L498) | The function returns `not_configured` when no authorization requirement exists. The [safe-outputs docs](https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/docs/src/content/docs/reference/safe-outputs.md#L14) say missing configuration blocks protected invocations. So `not_configured` means "not required", not a bypass. The plan should say so |
| "required gate not emitted" and "verdict accounting" | [gates.sh L153–172](https://github.com/addyosmani/factory/blob/8af116567166a0a16588b7ab1b9934ece0b775bc/template/.claude/scripts/gates.sh#L153-L172), [L219–242](https://github.com/addyosmani/factory/blob/8af116567166a0a16588b7ab1b9934ece0b775bc/template/.claude/scripts/gates.sh#L219-L242) | The mechanism is real, but it fires only when `gates.conf` adds `build` to the Python required list. The default `REQUIRED_FULL` is `types lint test` (L36). The ledger records this; the plan's table does not |
| ESF "separates profile execution from agent success" | [esf-gates L25–47](https://github.com/mitkox/esf/blob/7d27f841c26f3910dbe91ee07ca073e814f5f561/internal/verification/profile.go#L25-L47) | The lines list the profile fields only. The separation is the plan's interpretation; the evidence for it is the [exit-code verdict test](https://github.com/mitkox/esf/blob/7d27f841c26f3910dbe91ee07ca073e814f5f561/internal/verification/run_test.go#L91-L134). The ledger's "mandatory defaults true" is at L45–47, outside its cited validation range |
| Eve "mock firewall tests" | [eve-egress-tests L33–65](https://github.com/vercel-labs/eve-software-factory-template/blob/2e26691237c1e14fcb714fa34ab1dcc0b8de88f6/tests/github/egress.test.ts#L33-L65) | The range holds a docblock and the mock setup, with no assertions. Cite the assertion lines further down |
| Warp "negative convention fixture" | [warp-tests L70–85](https://github.com/warpdotdev/warp-factory-examples/blob/76f0f06f59a3c3d5fc29eb7699fe281073fa58c1/scripts/test_check_conventions.py#L70-L85) | The test starts at L79, and its assertions are at L87–88, outside the range. Use L79–L88 |
| Render egress is an allow-list by default, "contrary to dossier" | [render-egress L10–31](https://github.com/render-examples/software-factory/blob/21ce19613d86cb82ebf53a6e2b43ca6f39a25275/app/sandbox/egress.ts#L10-L31) | The default is an allow-list, but L28 returns `allow-all` when a repository's config opts out. The dossier claim is refuted as a default, not as a capability |
| Render "trusted rerun" | [render-verify L13–25](https://github.com/render-examples/software-factory/blob/21ce19613d86cb82ebf53a6e2b43ca6f39a25275/app/workflows/run-verify.ts#L13-L25) | The harness re-runs the configured commands and trusts only their exit codes, but inside the same sandbox the agent modified. It is independent of the agent's report, not of the agent's environment |
| Scorecard "check names" | [scorecard-checks L313–330](https://github.com/ossf/scorecard/blob/4c48271472229429091d1e65621856a377c13982/README.md#L313-L330) | Sample CLI output, cut off mid-list (more checks follow at L331+). It is not an authoritative list |
| Spec Kit "task identity/dependencies" (A06, A06 draft) | [spec-tasks L12–20](https://github.com/github/spec-kit/blob/f2010547121b3351e4923fe467205079e4593a32/templates/tasks-template.md#L12-L20) | Task IDs and "tests are OPTIONAL" are confirmed. Dependencies appear only through the `[P]` "no dependencies" marker; there is no dependency field |
| Spec Kit "arbitrary overlay removal" | [spec-overlay L22–39](https://github.com/github/spec-kit/blob/f2010547121b3351e4923fe467205079e4593a32/src/specify_cli/workflows/overlay/schema.py#L22-L39) | `remove` is an allowed operation. Whether gate steps are protected is decided outside this range, so "arbitrary" is not established |
| Spec Kit "plan gate" | [spec-plan L39–56](https://github.com/github/spec-kit/blob/f2010547121b3351e4923fe467205079e4593a32/templates/plan-template.md#L39-L56) | The gate is L39–41 ("GATE: Must pass before Phase 0 research"). L44–56 are the unrelated project-structure section |
| mastra-ai/softwarefactory-template licence "UNKNOWN; no root licence file" | [package.json L7](https://github.com/mastra-ai/softwarefactory-template/blob/71e78b38d51624160c66377e3c7e1bcf52c8ceca/package.json#L7) | No root licence file exists, but `package.json` declares `"license": "Apache-2.0"`. Record it as "Apache-2.0 declared, no licence text". Pattern-only handling stays correct |

All other cited permalinks, and the recorded licences of gh-aw, Spec Kit, AgentField, the shell factory, ESF, Eve,
Warp, Render, Scorecard, SLSA and swe-factory, matched.

## c) Missed practices

1. **M1: a gate that runs no tests must fail.** `ci/check.sh` runs `python3 -m unittest discover -s
   hosting/paperclip-hermes/tools/tests`, and `package.json` runs the same against `ci/renovate`, both under the
   Python 3.11 that CI pins.
   - Before 3.12, discovery that finds no tests prints "NO TESTS RAN" and, per the unittest documentation, still
     exits 0. A renamed directory or a changed file pattern would then pass silently.
   - This is the part of A01's concern that applies today, at S cost. Evidence, measured locally: on Python 3.11,
     discovery of an empty directory prints "Ran 0 tests" and "OK" and exits 0; Python 3.13 exits 5 in the same case.
2. **M2: GitHub-native release verification.**
   [actions/attest-build-provenance](https://github.com/actions/attest-build-provenance) produces signed provenance,
   and `gh attestation verify` checks it. It replaces A05's custom schema and consumer (see A05).
3. **M3: immutable releases** (see challenge 1). This is a platform control the plan did not consider, and it
   answers its "append-only replacement history" question directly.
4. **M4: gh-aw threat detection** ([docs](https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/docs/src/content/docs/reference/threat-detection.md)).
   A separate job scans agent output and code changes before any safe-output job writes. It is on by default when
   safe outputs are configured.
   - Note only. In WP6 the handoff manifest is produced by the trusted `ph-deploy` run, not by an agent.
   - Revisit if an agent ever emits data that a privileged job applies.

**Spot-check of two candidates the plan only skimmed.**

- **mattpocock/sandcastle** (MIT, `9ba134ec`). It runs its own factory on Actions.
  - Its review workflow uses `pull_request`, not `pull_request_target`, so a fork gets no secrets and a read-only
    token ([L4–6](https://github.com/mattpocock/sandcastle/blob/9ba134ec1218c5dbeb8afd751bbeba5bee9e989d/.github/workflows/agent-review.yml#L4-L6)).
  - It pushes with `--force-with-lease` against the head it reviewed ([L75](https://github.com/mattpocock/sandcastle/blob/9ba134ec1218c5dbeb8afd751bbeba5bee9e989d/.github/workflows/agent-review.yml#L75)).
  - It plants a canary value to detect environment leaks ([envLeaks.ts L16–17](https://github.com/mattpocock/sandcastle/blob/9ba134ec1218c5dbeb8afd751bbeba5bee9e989d/.sandcastle/verify/envLeaks.ts#L16-L17)).
  - The product already covers these: the review workflow is head-pinned with trusted triggers, and the kit has a
    per-service secret-delivery test (ADR "Required kit implementation", item 4). Nothing new to adopt.
- **open-inspect/background-agents** (MIT, `e51e6b64`). It uses a separate, minimal GitHub App as the
  review-submission identity
  ([GITHUB.md L94–97](https://github.com/open-inspect/background-agents/blob/e51e6b648e6943bee03f8cb34cc07f69c71ba375/docs/integrations/GITHUB.md#L94-L97)),
  and it brokers OAuth refresh tokens instead of injecting them into sandboxes
  ([SECRETS.md L4–6](https://github.com/open-inspect/background-agents/blob/e51e6b648e6943bee03f8cb34cc07f69c71ba375/docs/SECRETS.md#L4-L6)).
  - Both mean a hosted control plane, so they are disproportionate at this scale. The separate review identity
    already exists in WP6 decision 2 (the machine user approves only gate-verified bump PRs).

**Gap-matrix coverage.**

| Pillar | Supported recommendation after this review |
| --- | --- |
| 1 Workflows as code | A03 only, pending the operator. Without it, the pillar rests on the existing WP6 workflow design |
| 2 Modularity/reuse | A04 (AGENTS.md); module inputs already sit in WP8 |
| 3 Deterministic gates | M1. A01 is deferred, with the reason stated |
| 4 Writer/reviewer separation | **None, and the plan gives no reason.** The likely reason is that the product's review workflow and ADR decision 11 already cover it. The plan should say so |
| 5 Security/safe outputs | A02 |
| 6 Durability/observability | None. The plan's stated reason (it belongs to a future runner) holds |
| 7 Autonomy tiers | None after A04's change. CODEOWNERS, rulesets and environment reviewers are the enforced tiers |
| 8 Supply chain | A05 (P2) and challenge 1 |
| 9 Spec/decomposition | None. A06 is rejected as a duplicate of the issue structure |
| 10 Cost/quota | None. The plan's stated reason (low in this phase) holds |

## d) Ranked accepted items

| Rank | Item | Priority | Target | Corrected acceptance (checkable by CI or a script) |
| --- | --- | --- | --- | --- |
| 1 | A02 handoff boundary fixtures | P0 | Issue 7 (WP6), as added acceptance | (1) Each of these fixtures makes `sf-handoff.py` exit nonzero with a named reason, in `tools/tests`: wrong target, tag/SHA mismatch, an extra, missing or duplicate caller, a caller path outside the four allow-listed files, a `..` or absolute path, an unknown key, and a manifest produced for a different head. (2) A table of injection strings (shell metacharacters, newlines, a `uses:` line, a ruleset name, "clear the latch") placed in each free-text field never appears in any generated command, path or diff: a test asserts the generated diff touches only the four `uses:` lines. (3) The same inputs, serialized twice, give byte-identical manifests. (4) A rerun after a successful PR open is a no-op that reports the existing PR. (5) `actionlint` and `check-workflows.py` pass on the WP6 workflows |
| 2 | M1 zero-test guard | P1 | New issue under issue 23 | (1) `ci/check.sh` and `npm run test:renovate` fail when a discovery finds zero tests. (2) A bats test in `ci/tests/` runs the guard against an empty fixture directory and expects a nonzero exit and the message `no tests ran`. (3) The CI log on Python 3.11 shows the guard firing in that test |
| 3 | A04 instance AGENTS.md | P1 | Issue 9 (WP8) | (1) `templates/instance/AGENTS.md` exists and links only to files that exist in the template or to public product paths (checked by the link check WP9 adds). (2) It contains the sentence that it is guidance and that enforcement lives in CODEOWNERS, rulesets and environments. (3) The deny-list and markdownlint pass on it. (4) The template contains no repository-contract JSON |
| 4 | A05 release attestation | P2 | Issue 11 (WP11) | (1) `release.yml` has an attestation job pinned by SHA, with only `contents: read`, `id-token: write` and `attestations: write`; `test_release_workflow.py` asserts those permissions and that no other job gains `id-token`. (2) After the release, `gh attestation verify paperclip-hermes-kit-<tag>.tar.gz --repo <owner>/<repo> --signer-workflow <owner>/<repo>/.github/workflows/release.yml --source-ref refs/heads/main --source-digest <tag commit>` succeeds, and it fails on a byte-modified copy, with another `--signer-workflow`, with another `--source-ref` and with another `--source-digest`. The attestation job runs only in the release-created run, and only when the tag's commit equals `github.sha`; a test covers the later-push case, where they differ and the job fails without attesting. (3) The archive step uses a fixed entry time, and rebuilding the archive from the tag with the documented command reproduces the attached SHA-256 |
| 5 | A08 read-only ruleset check | P2 | Issue 21 | (1) `sf-bootstrap.sh rulesets --check` prints `match`, `drift`, `disabled` or `unreadable` per payload. (2) A bats test with a stub `gh` asserts that only GET requests are made. (3) Fixtures cover a disabled template, a 403 response and a changed required-workflow SHA |

## e) Corrected issue drafts (do not create)

### A02: comment to append to issue 7

**Title:** WP6 handoff: added boundary fixtures from the factory research review

**Body:** This extends decisions 3, 4 and 8–13; it does not restate or change them. `sf-handoff.py` validates a closed
manifest (fixed keys, canonical serialization) and generates a diff that touches only the target's four `uses:` lines.
The contract lives in the tool and its `tools/tests` suite; there is no separate schema tree. Request/effect separation
follows the gh-aw [safe-outputs pattern](https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/docs/src/content/docs/reference/safe-outputs.md#L8-L32);
the binding and replay tests to learn from are at
[L431–434](https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/actions/setup/js/safe_output_authorization.test.cjs#L431-L434)
and [L620](https://github.com/github/gh-aw/blob/1a0c687fc1606ee89406ef41f3ff0f729b2bad77/actions/setup/js/safe_output_authorization.test.cjs#L620).
Do not inherit its default-on-missing-configuration loader.

**Acceptance:** the five criteria in rank 1 of section d. The existing live probes and the ops-identity acceptance stay
as they are; these mock fixtures do not pass them.

### M1: new issue

**Title:** Fail CI when a test discovery runs zero tests

**Body:** `ci/check.sh` and `npm run test:renovate` call `python3 -m unittest discover` on Python 3.11. Before Python 3.12,
a discovery that finds nothing exits 0 (measured on 3.11: "Ran 0 tests", "OK"), so a moved test directory or a changed pattern
would pass silently. Add a guard, for example by parsing the `Ran N tests` line, or with a small wrapper that fails
when N is 0, and keep `ci/check.sh` as the single entry point. Part of issue 23.

**Acceptance:** the three criteria in rank 2 of section d.

### A04: comment to append to issue 9

**Title:** WP8: add an AGENTS.md pointer to the instance template

**Body:** Add `templates/instance/AGENTS.md` (format:
[agents.md](https://github.com/agentsmd/agents.md/blob/d001185d792eb6402a58e4cbef1c228b309ec25d/README.md#L5-L8)).
It points at the instance's checks, its release-pinned callers and the public contracts. It says plainly that it is
guidance, and that CODEOWNERS, rulesets and the required environment reviewers enforce policy. Do not add a separate
repository-contract or tier file. The existing WP8 schema acceptance covers the configuration files.

**Acceptance:** the four criteria in rank 3 of section d.

## Operator decisions (2026-11-29)

1. **A03:** deferred. No stage profile is added until a second component or an executor design consumes it.
2. **Challenge 1:** accepted. v0.1.0 ships as an immutable release, created as a draft by release-please and published
   once the archive and checksum are attached; repair is possible only while the release is a draft. This is added to
   issue 11 (WP11). Enabling immutable releases is a repository setting the operator applies.
