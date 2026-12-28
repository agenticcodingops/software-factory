# Ruleset payloads

These are [repository ruleset request payloads](https://docs.github.com/en/rest/repos/rules#create-a-repository-ruleset) and [organization ruleset request payloads](https://docs.github.com/en/rest/orgs/rules#create-an-organization-repository-ruleset). Committing them does not change GitHub settings. Required workflows need organization support for the `workflows` rule; if unavailable, retain operator-only merges. See [supported required-workflow events](https://docs.github.com/en/enterprise-cloud@latest/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets#supported-event-triggers).

`public-repo.json` protects `main`: no deletion or force pushes, squash PRs only, an approving CODEOWNER review of the latest push, resolved conversations and the `checks` status from GitHub Actions (15368). CODEOWNERS retains `@vibecoddingops`; bot review is supplementary. Organization admins have a `pull_request` bypass so the operator can merge their own PRs without self-approval. Limit that role to trusted operators. The bypass requires a PR but can bypass review and checks; operators should still wait for checks and resolve conversations. A numeric review count cannot enforce two distinct reviewing bots.

`org-release-notes-gate.json` adds the public repository's required release-notes workflow. Its selector includes only `software-factory` on `main`; it is a disabled template with unresolved repository ID and commit SHA. `org-release-notes-gate.pin.json` records the reviewed workflow's Git blob SHA, independently of branch history. At apply time the operator resolves the newest merged main commit that touched the workflow, verifies its contents blob against the pin, and renders the active API body (commands below). A later workflow change requires a reviewed pin update and re-application. Do not substitute a mutable ref or a bare `release-notes-gate` status context: unrelated workflows use the same Actions integration and could forge that status. The status remains informational. The ruleset pins only the YAML; that YAML runs the script from the default-branch head
([pull_request_target semantics](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request_target)).
The logic is trusted because main is protected by CODEOWNER review of the latest push and
the gate fails PRs touching its own script prefix, gate workflow, rulesets or [every CODEOWNERS location GitHub reads](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners)
(`.github/`, root, `docs/`), the tool installer it runs (`ci/install-tools.sh`), and workflow changes other than verified same-action, same-major pin bumps.
The captured main/head SHAs bind that [comparison](https://docs.github.com/en/rest/commits/commits#compare-two-commits),
including renames, and the 300-file cap fails closed. Only organization admins have a PR-only bypass of this workflow requirement.

The gate uses `pull_request_target` restricted to `main`, checks out `github.sha` (trusted default-branch code), and reads PR content only as API data. It compares tracked versions against current main, regardless of author. Required-workflow rules ignore event filters, so both the workflow job and script guard default-branch targets; the script posts no statuses or labels when the event targets another branch. A PR
retargeted during a run fails the gate; retargeting it to main afterwards requires a
reopen or new commit for re-evaluation. See the [required-workflow event rules](https://docs.github.com/en/enterprise-cloud@latest/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets#supported-event-triggers). Install the public branch and organization workflow payloads together using the by-hand section below. Agent merges stay disabled until `software-factory-main` reads back as active: the gate trust statement depends on these branch rules. Reopen existing PRs or push a new commit to trigger newly required workflows.

`public-release-tags.json` is a **disabled template** protecting `refs/tags/v*` against creation, update and deletion. It is for an organization with a release team, and this repository has none. Until then, use the [smaller rule for tags](../../../docs/ci.md#block-moving-and-deleting-release-tags), which needs no team: it blocks update and deletion for everyone and leaves creation open. To use the template, replace the Team `actor_id: 0` with a dedicated organization's release-actor team ID whose sole member is the machine user owning `RELEASE_PLEASE_TOKEN`, then set enforcement to `active`. Release Please creates tags with that token in `.github/workflows/release.yml`; the asset-upload `GITHUB_TOKEN` is not the tag actor. The only other bypass is the operator's OrganizationAdmin role, using `always` because tags have no PR path. Do not grant the shared Actions app (15368), Renovate, general write roles or agent accounts a bypass. Restrict release-token use to the reviewed release workflow. The release actor and operator must create version tags only at reviewed main commits; these rules restrict actors, not tag ancestry. Activate this tag protection before instances consume `github-tags` updates. Actions and instance-ref majors are labelled `needs-operator`. Action refs receive `agent-merge` only for digest, pinDigest, patch and minor updates; in this repository the gate permits only verified version-advancing pin bumps within one major. Runtime inputs, runners, workflow images and other workflow edits need the operator. The [Renovate README](../../../renovate/README.md) describes the exact conditions and limits.

`instance-repo.json` and `org-merge-gate.json` are also **disabled templates**. Bootstrap `hosting/paperclip-hermes/bootstrap/sf-bootstrap.sh rulesets [--apply]` resolves and applies these two templates. In operator-only mode callers stay under operator CODEOWNERS. Init enables the owner-less carve-out only after verifying the stem-keyed receipt, source ID, full org/tag/instance rulesets, active branch rule and separate machine user below maintain. Bootstrap merges selectors across instances, excludes the source repo and adds no instance bypass actor, except with the opt-in below ([Working alone](#working-alone)). Keep these templates disabled until the operator configures the instance and gate. Do not activate the instance branch template by itself: ADR 0001 excludes `ph-*.yml` callers from instance CODEOWNERS, so the org-required gate must protect them, or the operator must merge every caller change.

Before enabling `org-merge-gate.json`, replace `repository_id: 0` with the public source repository's numeric ID, the all-zero SHA with a **tagged release commit containing the implemented instance gate**, and the `sf-instance-*` selector with the intended instance names. Keep the source repo outside that selector. The `workflows` rule binds workflow path, source repository and SHA; a same-named check in a PR cannot satisfy it. Never substitute a mutable ref or a status named `sf-merge-gate`.

`sf-bootstrap.sh rulesets [--apply]` defaults to dry-run and manages all five
payloads below. It resolves and renders every body, listing and full existing
object before the first write, then applies and reads back each full object.
Repository listings use `includes_parents=false`; bootstrap refuses a full
100-entry listing instead of guessing at later pages. See the list/get endpoints
in the [repository rules API](https://docs.github.com/en/rest/repos/rules) and
[organization rules API](https://docs.github.com/en/rest/orgs/rules).
Without a configured release team, it prints `SKIPPED public-release-tags` and
applies the other four; leave this payload uninstalled until the team exists,
and do not consume `github-tags` updates meanwhile.
Until a tagged release containing `sf-merge-gate.yml` exists, bootstrap aborts at
its release-SHA precondition before applying anything, `public-repo.json` included.
The `.pin.json` file is reviewed content metadata, not an API payload.
Bootstrap performs the same notes-gate pin and team resolution as the by-hand
blocks and finds rulesets by name, adopting hand-applied rulesets in place.
All three blocks remain the documented fallback when bootstrap cannot run,
including before the first gate release.

`sf-bootstrap.sh rulesets --external-source` is for an instance whose operator does not own the
source repository. It manages only `instance-repo.json` and records `external_source` in
`bootstrap.json`; the receipt then lists that one ruleset, so the merge mode stays
`operator-only`. It refuses a release team, and an instance whose receipt already lists
source-side rulesets. `--check` then expects one match.

`sf-bootstrap.sh rulesets --check` performs the same resolution and only GETs.
It writes no receipt or configuration and needs no operator-login verification
for writes. In payload order it reports `match`, `disabled`, `drift` (absent or
active but different), `unreadable` (listing/full GET failed) or, for tags with no
team, `skipped`. It exits 0 only for five matches; all other results exit 1 after
every status is printed. `--check --apply` refuses before any request.

| Payload | Endpoint | Applied by |
| --- | --- | --- |
| `public-repo.json` | `repos/agenticcodingops/software-factory/rulesets` | bootstrap `rulesets` after a gate release; operator, by hand until then |
| `instance-repo.json` | the instance's `repos/OWNER/REPO/rulesets` | bootstrap `rulesets` |
| `org-merge-gate.json` | `orgs/agenticcodingops/rulesets` | bootstrap `rulesets` |
| `org-release-notes-gate.json` | `orgs/agenticcodingops/rulesets` | bootstrap `rulesets`; operator, by hand until the first gate release |
| `public-release-tags.json` | `repos/agenticcodingops/software-factory/rulesets` | bootstrap `rulesets`; operator, by hand until the first gate release |

Do not POST organization payloads to a repository endpoint. An authenticated operator applies these settings; local CI does not apply or verify live enforcement.

For acceptance, list each endpoint, then fetch each managed ID at `ENDPOINT/ID`. Compare committed fields after removing server metadata (`id`, timestamps, source and links), sorting unordered rule/condition arrays and accounting for documented API defaults. A list response is only a summary and cannot establish payload equality. Verify the release team membership separately and test that an agent cannot create, replace or delete a `v*` tag, while the release actor can create one at a reviewed main commit. Verify a forged `release-notes-gate=success` does not satisfy the required workflow after the real gate fails. Retarget a PR away from main during the gate run and back; verify the required workflow is not green on that head until a reopen or push re-evaluates it. This apply/readback acceptance remains an operator step.

## Working alone

`sf-bootstrap.sh rulesets --external-source --solo-operator` is an explicit opt-in for an operator
who is the only reviewer. Bootstrap opens its pull requests as the operator, and
[authors cannot approve their own pull requests](https://docs.github.com/en/pull-requests/how-tos/review-pull-requests/approving-a-pull-request-with-required-reviews),
so without it one person can merge nothing. The committed `instance-repo.json` keeps an empty bypass
list. Bootstrap adds one actor when it renders the body:
`{"actor_type": "User", "actor_id": <operator account ID>, "bypass_mode": "pull_request"}`.

- **Who.** One named account
  ([user bypass actors](https://github.blog/changelog/2026-05-07-repository-rulesets-user-bypass-and-branch-renaming/)).
  A later admin or organization owner gets no bypass from this ruleset, and neither does the machine user.
- **What it skips.** On a pull request, every rule of this ruleset: approval, CODEOWNER, last push,
  open conversations and squash only. Actors in this mode
  ["can only bypass rules on pull requests"](https://docs.github.com/en/rest/repos/rules#create-a-repository-ruleset),
  so a direct push, a force push and deletion of `main` stay blocked for the operator too. Environment
  reviews are separate and stay.
- **Why it needs `--external-source`.** `org-merge-gate` asks for a CODEOWNER approval of the current
  head and has no bypass, so the operator's own PRs would stay blocked. This also rules out carve-out
  mode and a release team.
- **Why one reviewer.** With two reviewers the other one can approve, and the bypass would only weaken
  that. Bootstrap refuses to apply or check until `rulesets --no-solo-operator --apply` has run.

The choice is `solo_operator` in `bootstrap.json` and, as the account ID, in the receipt.
`--check` reports drift if the bypass, either record or the account differs. `--apply` without a flag
refuses if the two records differ, so a change to one file alone never turns the bypass on. GitHub returns
`bypass_actors` only to a caller with write access to the ruleset, so no workflow can check this: the
operator runs `rulesets --check`. No live run has proved the `User` actor yet: the REST page and the
changelog document it, but GitHub's "Creating rulesets" page still lists only roles, teams and apps.

## Applying the public-repository payloads by hand

This is an operator action: an organization admin uses their own `gh auth login`,
from a checkout of the reviewed commit. CI and agents never run these commands.
The gate ruleset is named `software-factory-release-notes-gate`; resolve its reviewed
workflow content to the newest default-branch commit touching that path before rendering.
The [commits API](https://docs.github.com/en/rest/commits/commits#list-commits) accepts `sha` and `path`;
the [contents API](https://docs.github.com/en/rest/repos/contents#get-repository-content) returns a Git blob `sha`.
The [org rules API](https://docs.github.com/en/rest/orgs/rules) accepts workflow `repository_id`, `sha` and `path`.

The commands require standalone `jq`, `gh` and `diff` on PATH. Each JSON projection
is rendered to a temporary file with a checked exit status before comparison.
Run each Bash subshell below as a standalone command. Do not chain it with `&&`, `||` or `if`, which can disable errexit
([Bash conditional command rules](https://www.gnu.org/software/bash/manual/html_node/The-Set-Builtin.html)).
Export `OPERATOR_LOGIN=<organization-admin login>` before running a block. Each block
stops before any API write if `gh api user` returns a different login or OPERATOR_LOGIN
is unset. Use `gh auth switch` to select the configured organization-admin account
([GitHub CLI account switching](https://cli.github.com/manual/gh_auth_switch)).

Apply `software-factory-main` first. It takes effect at once: squash only, CODEOWNER
approval of the latest push, and the `checks` status. Open PRs need that status on their
head. The later bootstrap `rulesets` run finds this ruleset by name and updates it in place.

```bash
(
set -euo pipefail
login=$(gh api user --jq .login) || exit 1
[ "$login" = "${OPERATOR_LOGIN:?set OPERATOR_LOGIN to the organization-admin login}" ] || { echo "active gh login '$login' is not OPERATOR_LOGIN; run gh auth switch" >&2; exit 1; }
echo "$login"
command -v jq >/dev/null
command -v gh >/dev/null
f=hosting/paperclip-hermes/rulesets/public-repo.json
jq -e . "$f" >/dev/null
id=$(gh api 'repos/agenticcodingops/software-factory/rulesets?per_page=100&includes_parents=false' --paginate --jq '.[] | select(.name=="software-factory-main") | .id') || exit 1
[[ -z $id || $id =~ ^[1-9][0-9]*$ ]] || { echo 'ruleset lookup is ambiguous or failed' >&2; exit 1; }
if [ -z "$id" ]; then id=$(gh api --method POST repos/agenticcodingops/software-factory/rulesets --input "$f" --jq .id) || exit 1
else gh api --method PUT "repos/agenticcodingops/software-factory/rulesets/$id" --input "$f" >/dev/null || exit 1; fi
[[ $id =~ ^[1-9][0-9]*$ ]] || { echo 'ruleset ID is unresolved' >&2; exit 1; }
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
readback=$scratch/readback
gh api "repos/agenticcodingops/software-factory/rulesets/$id" > "$readback"
jq -S '{name,target,enforcement,bypass_actors,conditions,rules} | del(.bypass_actors[] | select(.actor_type == "OrganizationAdmin" and .actor_id == null) | .actor_id)' "$f" > "$scratch/expected"
jq -S --slurpfile want "$f" '{name,target,enforcement,bypass_actors,conditions,rules} | del(.bypass_actors[] | select(.actor_type == "OrganizationAdmin" and .actor_id == null) | .actor_id) | .rules |= map(. as $r | (first($want[0].rules[] | select(.type == $r.type)) // null) as $w | if $w != null and .parameters then .parameters |= with_entries(select(.key as $k | ($w.parameters // {}) | has($k))) else . end)' "$readback" > "$scratch/actual"
diff "$scratch/expected" "$scratch/actual"
)
```

```bash
(
set -euo pipefail
login=$(gh api user --jq .login) || exit 1
[ "$login" = "${OPERATOR_LOGIN:?set OPERATOR_LOGIN to the organization-admin login}" ] || { echo "active gh login '$login' is not OPERATOR_LOGIN; run gh auth switch" >&2; exit 1; }
echo "$login"
command -v jq >/dev/null
command -v gh >/dev/null
d=hosting/paperclip-hermes/rulesets; f=$d/org-release-notes-gate.json; p=$d/org-release-notes-gate.pin.json
jq -e . "$f" >/dev/null
path=$(jq -er .path "$p")
blob=$(jq -er .blob_sha "$p")
[[ -n $path && $blob =~ ^[0-9a-f]{40}$ ]] || { echo 'workflow pin is unresolved' >&2; exit 1; }
sha=$(gh api "repos/agenticcodingops/software-factory/commits?sha=main&path=$path&per_page=1" --jq '.[0].sha') || exit 1
[[ $sha =~ ^[0-9a-f]{40}$ ]] || { echo 'workflow commit is unresolved' >&2; exit 1; }
actual_blob=$(gh api "repos/agenticcodingops/software-factory/contents/$path?ref=$sha" --jq .sha) || exit 1
[ "$actual_blob" = "$blob" ] || { echo 'workflow at main differs from the reviewed pin' >&2; exit 1; }
repo_id=$(gh api repos/agenticcodingops/software-factory --jq .id) || exit 1
[[ $repo_id =~ ^[1-9][0-9]*$ ]] || { echo 'repository ID is unresolved' >&2; exit 1; }
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
body=$scratch/body
readback=$scratch/readback
jq --arg sha "$sha" --argjson id "$repo_id" '.enforcement = "active" | .rules[0].parameters.workflows[0] |= (.sha = $sha | .repository_id = $id)' "$f" > "$body"
id=$(gh api 'orgs/agenticcodingops/rulesets?per_page=100' --paginate --jq '.[] | select(.name=="software-factory-release-notes-gate") | .id') || exit 1
[[ -z $id || $id =~ ^[1-9][0-9]*$ ]] || { echo 'ruleset lookup is ambiguous or failed' >&2; exit 1; }
if [ -z "$id" ]; then id=$(gh api --method POST orgs/agenticcodingops/rulesets --input "$body" --jq .id) || exit 1
else gh api --method PUT "orgs/agenticcodingops/rulesets/$id" --input "$body" >/dev/null || exit 1; fi
[[ $id =~ ^[1-9][0-9]*$ ]] || { echo 'ruleset ID is unresolved' >&2; exit 1; }
gh api "orgs/agenticcodingops/rulesets/$id" > "$readback" || exit 1
jq -S '{name,target,enforcement,bypass_actors,conditions,rules} | del(.bypass_actors[] | select(.actor_type == "OrganizationAdmin" and .actor_id == null) | .actor_id)' "$body" > "$scratch/expected"
jq -S '{name,target,enforcement,bypass_actors,conditions,rules} | del(.bypass_actors[] | select(.actor_type == "OrganizationAdmin" and .actor_id == null) | .actor_id)' "$readback" > "$scratch/actual"
diff "$scratch/expected" "$scratch/actual"
)
```

For `software-factory-release-tags`, wait until the dedicated release team exists. The
[smaller rule `software-factory-tags`](../../../docs/ci.md#block-moving-and-deleting-release-tags) needs no team and can
be on before, and together with this one. Neither bootstrap nor its receipt manages it.
Never apply the tag payload while `actor_id` is 0. Until the team exists, leave this
ruleset uninstalled and instances must not consume `github-tags` updates. Render the
team ID into a temporary body and never commit it:

```bash
(
set -euo pipefail
login=$(gh api user --jq .login) || exit 1
[ "$login" = "${OPERATOR_LOGIN:?set OPERATOR_LOGIN to the organization-admin login}" ] || { echo "active gh login '$login' is not OPERATOR_LOGIN; run gh auth switch" >&2; exit 1; }
echo "$login"
command -v jq >/dev/null
command -v gh >/dev/null
f=hosting/paperclip-hermes/rulesets/public-release-tags.json
jq -e . "$f" >/dev/null
team=$(gh api "orgs/agenticcodingops/teams/$RELEASE_TEAM_SLUG" --jq .id) || { echo 'release team lookup failed' >&2; exit 1; }
[[ $team =~ ^[1-9][0-9]*$ ]] || { echo 'release team is unresolved' >&2; exit 1; }
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
body=$scratch/body
readback=$scratch/readback
jq --argjson team "$team" '(.bypass_actors[] | select(.actor_type=="Team") | .actor_id) = $team | .enforcement = "active"' "$f" > "$body"
id=$(gh api 'repos/agenticcodingops/software-factory/rulesets?per_page=100&includes_parents=false' --paginate --jq '.[] | select(.name=="software-factory-release-tags") | .id') || exit 1
[[ -z $id || $id =~ ^[1-9][0-9]*$ ]] || { echo 'ruleset lookup is ambiguous or failed' >&2; exit 1; }
if [ -z "$id" ]; then id=$(gh api --method POST repos/agenticcodingops/software-factory/rulesets --input "$body" --jq .id) || exit 1
else gh api --method PUT "repos/agenticcodingops/software-factory/rulesets/$id" --input "$body" >/dev/null || exit 1; fi
[[ $id =~ ^[1-9][0-9]*$ ]] || { echo 'ruleset ID is unresolved' >&2; exit 1; }
gh api "repos/agenticcodingops/software-factory/rulesets/$id" > "$readback" || exit 1
jq -S '{name,target,enforcement,bypass_actors,conditions,rules} | del(.bypass_actors[] | select(.actor_type == "OrganizationAdmin" and .actor_id == null) | .actor_id)' "$body" > "$scratch/expected"
jq -S '{name,target,enforcement,bypass_actors,conditions,rules} | del(.bypass_actors[] | select(.actor_type == "OrganizationAdmin" and .actor_id == null) | .actor_id)' "$readback" > "$scratch/actual"
diff "$scratch/expected" "$scratch/actual"
)
```

The expected result is an empty diff and exit status 0. Each filter drops
`"actor_id": null` returned for an OrganizationAdmin bypass actor; the
[API ignores actor_id for that type](https://docs.github.com/en/rest/repos/rules#create-a-repository-ruleset).
A Team actor's null or changed ID still appears in the diff.
For `software-factory-main`, the readback side also keeps only the rule parameters
set by the committed payload because GitHub returns extra parameters:
`dismissal_restriction`, `require_extra_approval_for_unattributed_changes`,
`required_reviewers` and `do_not_enforce_on_create`. These extra parameters were observed on
2026-11-27 in GitHub ruleset readbacks of existing repository rulesets in the same
organisation; the [repository ruleset response documentation](https://docs.github.com/en/rest/repos/rules#get-a-repository-ruleset)
lists all four.
Every committed field, and any rule type absent from the payload, is still compared.
Any remaining diff line means
the apply failed unless it is a documented API default, which the operator records in
this README in a reviewed PR. Do not normalize other fields without a real readback.
Each ID lookup uses [`gh api --paginate`](https://cli.github.com/manual/gh_api) to
search every page; multiple exact-name matches fail the single-positive-ID check.
Check listings for duplicate names before applying: the
[repository rules API](https://docs.github.com/en/rest/repos/rules) supports `includes_parents`
and caps `per_page` at 100. Use the [teams API](https://docs.github.com/en/rest/teams/teams)
to verify membership. A later workflow change needs the blob pin updated in a reviewed
PR and the gate ruleset re-applied after merge. Renovate action bumps to the gate workflow
arrive as a separate `needs-operator` PR because its content is blob-pinned; update
`blob_sha` in `org-release-notes-gate.pin.json` in that same PR using
`git hash-object .github/workflows/release-notes-gate.yml`. Other workflow files
retain the verified pin-only exception.

## Instance merge gate

`sf-merge-gate.yml` and `ref-bump-check.py` are implemented. Keep `merge_mode`
operator-only and operator ownership of callers until the organization supports
required workflows, the operator applies the pinned ruleset, and the live probes
below pass. Local tests cannot prove enforcement. A tagged release containing the
gate satisfies the release-SHA precondition; a branch head alone does not.

The gate reports `not-gated` for changes outside gated paths, `bump-verified` for
PRs containing only verified mechanical caller bumps, `codeowner-approved` for
other changes with CODEOWNER approval of the current head, or `blocked`.
CODEOWNERS is read at the event base, never the PR merge commit. The last matching
line with owners decides; teams, e-mail owners and unsupported patterns fail
closed. A change to a root or `docs/` CODEOWNERS file needs an owner of
`.github/CODEOWNERS`. After human approval, re-run the gate or close and reopen the PR;
after an ops handoff or other ops evidence change, start a fresh pull_request event (close and reopen the PR, or push), because a re-run keeps the original event's base SHA.
The machine user approves only through
`tools/sf-approve.py --repo OWNER/REPO --pr NUMBER` (dry-run default, add
`--apply` to approve). It refuses Actions and classic tokens, roles at or above
maintain, invalid receipts/source/rules/mode, suspect or pending runs, a newest
unsuccessful run, missing gate job, ambiguous verdicts, another head/PR/pin,
non-mechanical files or uses contexts, shadows, latches or uncovered history.
It rechecks the PR's head, state and base branch, the run and its attempt, the job
and the login predicate, then approves only that commit.
One approval remains required.
Approving owners must still have write, maintain or admin permission; failed
permission reads do not count as approval. CODEOWNERS is decoded as UTF-8.

A green gate from before a latch must not be relied on. Re-run the gate after
latch, clearance or ruleset changes before merging; after an ops handoff or other ops evidence change, start a fresh pull_request event (close and reopen the PR, or push), because a re-run keeps the original event's base SHA.
PR5's sf-approve must re-evaluate refuses_login immediately before approving
and refresh the ops checks before merging a mechanical bump. Required-workflow
verdicts are point-in-time evidence; PR3 does not dispatch open-PR reruns.
The implemented sf-approve.py re-evaluates this predicate and prints the
before-merge reminder; refreshing ops evidence is the merger's step, using a
fresh pull_request event after any ops evidence change because a re-run keeps
the original event's base SHA.

Ordinary caller bumps may change only `jobs.<id>.uses` pins and require published, non-draft, non-prerelease version tags
that peel to the new SHA and are reachable from source main, resolved through
`git/ref/heads/main` to an immutable comparison SHA. Caller edits are compared
against the PR merge base; config, CODEOWNERS and handoff evidence use the event
base SHA. Ops bumps additionally
require every changed target's live `sf-approved-sha` and exact ops federation on
every identity used, including the vault identity and a cross-tenant twin. The VM
is read again after the credentials and must be the same VM with the same tag. Recovery
tags do not qualify. An approved ops rollback can use an older version.

The monitor changes alone, on one uses line, to a SHA and tag already present in
an ops entry at base. It performs no Azure login. Renovate no longer groups the monitor
(`renovate/instance.json` disables it), so any other monitor ref change needs a
CODEOWNER. The handoff tool in PR8 will offer `sf-handoff.py monitor --target <T>`;
start a fresh pull_request event (close and reopen the PR, or push) after the target's ops handoff merges, because a re-run keeps the original event's base SHA.

Source PRs run classify with contents read only, no environment and no OIDC. With
complete job fields and a successful rules readback showing no gate rule, the gate
job is skipped. Missing context or failed readback selects instance mode: on a
source PR this enters the source plan environment and fails red. Required-workflow
[event filters are ignored](https://docs.github.com/en/enterprise-cloud@latest/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets#supported-event-triggers).
The discriminator never relies on a repository-name pattern or workflow-ref suffix.

### Clearance and permanent latch

The base receipt has `gate_sha`, `source_repository_id` and optional
`rulesets: {<payload file stem>: ruleset_id}`. Only the five payload stems in this
directory qualify, excluding `.pin.json`. Old receipts without `rulesets` mean the
gate rule is missing. The rule must match the receipt's ID, source ID and SHA.

The repository variable `SF_MERGE_GATE_CLEARANCE` is compact canonical JSON, with
keys in this order: `v` (integer 1), `mode` (`carve-out` or `operator-only`),
`anchor` (40 lowercase hex), `ruleset_id`, `gate_sha`, `cleared_at`
(`YYYY-MM-DDTHH:MM:SSZ`). In carve-out mode the rule ID is positive and gate SHA
is 40 lowercase hex; in operator-only mode both are null. Empty or noncanonical
clearance refuses logins. Init writes the first clearance once after its PR merges and records
clearance_initialized privately; it never replaces an existing or deleted value.
The Owner's `sf-bootstrap.sh gate-clear` reviews commits and statuses, checks
admin login, machine role, rule and shadows, and requires --confirm at a clean head.
Only in operator-only mode may the machine user be absent.

A credential-free latch job appends a failure status with context
`sf/merge-gate-latch` on that anchor only after successful reads positively show
carve-out mode and a missing or receipt-mismatched gate, or an organization gate
rule that follows a `ref` with no pinned gate rule beside it. An error in those reads
refuses this run without appending a permanent status. An existing latch status is
reused without another POST; if only that status listing fails, the job still appends,
because the gate is already known to be missing. Any status with
that context latches, regardless of creator or state. The
[statuses API](https://docs.github.com/en/rest/commits/statuses) offers create and
read operations, with no update or delete. Restoring the rule or closing or
deleting the `merge-gate-missing` issue changes nothing. After a re-pin or
recreation of the org merge gate, logins refuse because the clearance names the old
rule; that refusal alone appends no status. It ends with gate-clear, or when
`rulesets --apply` refreshes the clearance at head after verifying carve-out CODEOWNERS, no latch at either
anchor and complete old-pin gate_runs_cover history. An uncovered caller commit
or unreachable anchor requires the Owner's review. Noncanonical clearance needs
gate-clear; absent/operator-only/current clearances are untouched. Bootstrap uses
shared format_clearance, parse_clearance and latch_statuses. Publish the changed
receipt through init's bootstrap PR promptly; until it merges the monitor may
latch the anchor, and the Owner then needs gate-clear.

One overlap stays: a latch job that got the old clearance before the refresh, and
posts after the refresh read the statuses again, latches the old anchor only. The job
cannot read the variable again, because GITHUB_TOKEN has no variables scope (see
below). The effect is small. The refresh proved gate coverage up to the new anchor,
decision 11 checks every later caller or CODEOWNERS change, and logins refuse while
the gate is missing. If the gate is still missing, the next latch job that gets the new
clearance latches the new anchor.

GITHUB_TOKEN cannot write variables: its
[permissions table](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#permissions)
has no variables scope, and
[repository variable writes](https://docs.github.com/en/rest/actions/variables#create-a-repository-variable)
need a separate Variables write or classic repo credential. No workflow credential
may have that permission. Bootstrap verifies a separate machine user below maintain;
sf-approve also checks role_name and rejects X-OAuth-Scopes. These are client-side
checks: fine-grained Variables read-only and no Variables, Environments or
Administration write, plus the operator's P23 denial probe, form the boundary.

ph-plan's merge-gate-missing failure is advisory: instance-repo.json has no required status check, because a same-named job could satisfy one. While the owner-less caller line is present and the org rule is inactive (repository renamed, disabled, evaluate mode or re-pinned), every workflow login except ops refuses and ops only deallocates. A credential-free latch job in ph-plan and the monitor appends a latch status no workflow token can remove. Logins stay latched after restoration until the Owner runs `sf-bootstrap.sh gate-clear`; closing, editing or deleting the merge-gate-missing issue changes nothing. Caller changes merged during the window stay on main and the open alert lists them; deleting a caller is detected but not undone.

Recovery is operator-only, in this order: run `sf-bootstrap.sh gate-clear` without `--confirm`, review the commit list it prints, and revert what you did not approve. Do not review from the alert: it starts at the newest CODEOWNERS commit, so it misses a caller commit made before that one. The list is printed even while the window is open, and the command then refuses until the gate is back. Next restore the rule or re-run `sf-bootstrap.sh init --apply` (which restages operator-only CODEOWNERS unless every carve-out condition verifies again). If the latched anchor is still the head of main, merge a reviewed commit first, because gate-clear refuses a head that carries a latch. Run `sf-bootstrap.sh gate-clear --confirm <head> --apply` last. A window shorter than the 15-minute monitor cadence with no ph-plan run inside it refuses live while open but is not latched afterwards; decision 11's history check still refuses uncovered caller commits. An org-level variable of the same name applies only after an admin deletes the repository variable. The machine user must have no Variables or Environments write credential; until P23 passes, treat the latch as advisory against that user. Humans can still approve during the window; the monitor detects it on its 15-minute check. sf-approve.py trusts only a ruleset run bound to the source repository and gate_sha, with the newest such run deciding (P15).

Decision 11 also requires evidence for every post-anchor squash commit changing a
ph caller or any CODEOWNERS location. Each must have one merged associated PR and
a successful PR run referencing the cleared gate SHA, with a successful job named
`gate`. A run that lists pull requests must list that PR on the default branch. A direct push, missing evidence, skipped job, denied read or incomplete
pagination refuses logins; more than 200 touching commits requires a fresh Owner
anchor. Caller names include digits, uppercase, underscores and dots, including
previous names on renames. History comes only from the anchor-to-ref comparison,
whose merge base must equal the anchor. Every comparison page must agree on the
post-anchor commit count and contain the expected number of unique commits;
missing, duplicate or malformed entries refuse login. At most 100 pages of 100
post-anchor commits are accepted. Every interval commit's complete file list is
checked, so commit dates and path-list ordering cannot hide a touching commit.
When ref equals the anchor, the interval is empty and no history requests are
needed. Pre-anchor history never consumes this limit or prevents a fresh
clearance from restoring logins. Each post-anchor commit costs at least one
file-list request per login, so a long interval is another reason for gate-clear.
In operator-only mode this history check is deliberately omitted: no org gate is
required and CODEOWNER review already covers every caller/CODEOWNERS change.

Accepted orchestrator refinement: while latched, mechanical approval is
disabled but current-head CODEOWNER approval can still pass. Blocking human-approved
recovery PRs as well would deadlock the Owner because the instance ruleset has no
bypass actor. Logins stay refused independently until the Owner clears the latch.
The `gate-latch` CLI reports latch state without decision-11 history because its
job has only contents read and statuses write; that output never means login is
allowed. Exit 1 means a status POST failed; exit 2 means evaluation or output
failed and must not be reported as latch-write-failed. Exit 0 includes an already
latched anchor (`posted=true` means the permanent status is present). PR6 must
handle exit 2 as an evidence/runner error. Alerts are display only.

### Assumptions for live probes

These are unverified assumptions; malformed or unavailable evidence fails closed.
No live probe was performed in local tests.

- P2: [ruleset-run OIDC](https://docs.github.com/en/actions/reference/security/oidc)
  supplies the exact immutable sub and job_workflow_ref with environment plan.
  Public print-claims emits neither job_workflow_sha nor event_name: inspect
  referenced_workflows[].sha and the run metadata's event, or token claims, by
  hand. Self SHA comes from rules readback; federation binds the receipt-pinned
  ref. Failed plan login sends ops bumps to a CODEOWNER. If the gate job gets no
  OIDC token, print-claims prints a warning and ref-bump-check still runs.
- P7: re-running after current-head approval satisfies the ruleset; after an ops handoff or other ops evidence change, start a fresh pull_request event (close and reopen the PR, or push), because a re-run keeps the original event's base SHA. Fallback: close and reopen the PR.
- P8: [branch rules](https://docs.github.com/en/rest/repos/rules#get-rules-for-a-branch)
  include the organization workflows rule's source type, ID, path, repository ID
  and SHA with GITHUB_TOKEN contents read. Read errors refuse trust.
- P12: [job context](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#job-context)
  includes all four workflow fields on source and ruleset runs. Record distinct
  verbatim SF_JOB_CONTEXT JSON-object payloads as evidence only; echoed scripts
  containing non-JSON marker payloads are ignored. SF_GATE_SELF appears only when
  ref-bump-check reaches a plan login for an ops bump. An ordinary instance PR or
  a latched gate shows SF_JOB_CONTEXT, SF_OIDC_CLAIMS and SF_GATE_VERDICT but no
  SF_GATE_SELF. Confirm instance rules readback lists the gate. No suffix is assumed.
- P15: [workflow runs](https://docs.github.com/en/rest/actions/workflow-runs) expose
  path, head_sha, conclusion and referenced_workflows. The collector accepts the
  exact source workflow path followed by the receipt's gate SHA in path, or in
  a referenced_workflows entry with both the exact path and matching sha.
  sf-approve requires event pull_request and head_sha equal to the PR head in
  both forms. Every gate run must be completed; the highest positive run ID
  decides, older failures are permitted, and every gate-named look-alike refuses
  as suspect. A nonempty pull_requests list must name this PR and its base branch;
  an empty or absent list is accepted. Record that list and run_attempt too: a new
  attempt during evaluation refuses. Recheck the listing and jobs before approval. The
  [jobs API](https://docs.github.com/en/rest/actions/workflow-jobs) names the
  successful job `gate`. Decision 11 refuses until this evidence matches.
  Runs in public repositories, read on 2026-12-27, show another form for a workflow
  that a ruleset requires: path is only `.github/workflows/<file>`, without source and
  SHA, referenced_workflows lists only the workflows that the file calls, and
  workflow_url contains `/actions/required_workflows/`. Those rules follow a branch;
  a rule with a `sha` was not seen. If the gate's runs have this form too, the collector,
  sf-approve and decision 11 refuse every one of them: no machine approval, and no
  login after a caller change until gate-clear. Do this probe before you rely on
  carve-out mode. One shared matcher waits for its result (issue 82).
- P16: [vars](https://docs.github.com/en/actions/reference/workflows-and-actions/variables)
  supplies SF_MERGE_GATE_CLEARANCE to a ruleset run. An empty value refuses
  logins and appends no latch status.
- P17: statuses write can append to an older default-branch anchor, and listing
  returns every status, across pages, for the latch context.
- P23: the machine-user token receives 403 for repository-variable PATCH and
  environment-variable creation. Bootstrap checks the separate machine-user role
  below maintain; sf-approve rejects X-OAuth-Scopes and checks role_name. These
  checks do not prove token permissions: the operator performs both denial probes
  and treats the latch as advisory against that user until they pass.
- P24 (new in PR3): [commit-to-PR reads](https://docs.github.com/en/rest/commits/commits#list-pull-requests-associated-with-a-commit)
  return the squash PR with merge_commit_sha equal to the commit using
  pull-requests read. Missing or ambiguous evidence refuses login.
- P25 (new in PR3): plan can read target-RG
  [VMs and tags](https://learn.microsoft.com/en-us/rest/api/compute/virtual-machines/list)
  and [ops federated credentials](https://learn.microsoft.com/en-us/rest/api/managedidentity/federated-identity-credentials/list)
  in the vault and target twin. Otherwise every ops bump needs a CODEOWNER.
- P26 (PR3 review fix): [commit comparison](https://docs.github.com/en/rest/commits/commits#compare-two-commits)
  with per_page=100 and page returns the complete post-anchor commits collection;
  ahead_by and behind_by describe the full interval on every page, and
  merge_base_commit.sha identifies the anchor. Missing or inconsistent metadata,
  an unexpected page length, duplicate SHA or an omitted ref refuses login.

- P27 (PR3 carry-forward): the gate job's GITHUB_TOKEN can read
  `GET /repos/{instance}/collaborators/{login}/permission` through the
  [collaborator permission API](https://docs.github.com/en/rest/collaborators/collaborators#get-repository-permissions-for-a-user).
  Confirm this in a scratch instance PR before making the gate required. If it
  cannot, every CODEOWNER approval is ignored: failed permission reads do not
  count as approval.
- PR4 team resolution: [teams by slug](https://docs.github.com/en/rest/teams/teams#get-a-team-by-name)
  returns a positive integer id; absent, zero or boolean IDs refuse. Verify
  membership separately. OrganizationAdmin may read back with actor_id null;
  only that actor ignores the field, while a Team null/different ID refuses.
- PR4 E2: zizmor 1.16.3 reports dangerous-triggers on the on: key (line 3), even
  though pull_request_target stays on line 5. The scoped file:line entry must
  silence that finding under the full strict offline collection.

- PR5 source lookup: [GET /repositories/{id}](https://docs.github.com/en/rest/repos/repos#get-a-repository)
  returns full_name equal to the gate source; otherwise sf-approve refuses.
- PR5 role_name is read/triage/write for allowed roles and maintain/admin for
  privileged roles; the legacy permission field maps maintain to write.
- PR5 fine-grained [GET /user](https://docs.github.com/en/rest/users/users#get-the-authenticated-user)
  has no [X-OAuth-Scopes](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps)
  header, while classic tokens do; sf-approve refuses any presence.
- PR5 [Actions workflow-permissions PUT](https://docs.github.com/en/rest/actions/permissions#set-default-workflow-permissions-for-a-repository)
  blocked by org/enterprise policy fails or differs on readback; init refuses.
- PR5 [environment-variable precedence](https://docs.github.com/en/actions/reference/workflows-and-actions/variables):
  environment values shadow repository values; clearance writers and sf-approve
  enumerate every environment and refuse case-insensitive shadows.
- P10: under last-push approval the pushing account cannot approve. Either the
  machine user pushes and the Owner approves, or the Owner pushes and the machine
  user approves through sf-approve.py. Verify the pairing on a scratch PR;
  after an ops handoff or other ops evidence change, start a fresh pull_request event (close and reopen the PR, or push), because a re-run keeps the original event's base SHA.

## Rollout

Every step is an operator action. CI and agents never run these live settings,
release, probe or trust commands. Bootstrap `rulesets` is dry-run by default.

1. Create the dedicated release team in the source owner's organization. Verify
   its sole member is the operator account owning RELEASE_PLEASE_TOKEN. Until it
   exists, the tag ruleset is skipped and instances must not consume github-tags.
2. Review E2 and merge PR3, PR4 and PR5 through the OrganizationAdmin
   pull-request bypass. The notes gate flags changes to its workflow and rulesets
   and adds its own needs-operator label; use the admin bypass for this PR.
   E2 moves the inline ignore to scoped configuration and changes the workflow
   blob and reviewed pin. The hand-applied org ruleset keeps its older commit
   working until the operator re-applies. The exception is documented by
   [zizmor ignore configuration](https://docs.zizmor.sh/configuration/#rules-id-ignore)
   and [dangerous-triggers](https://docs.zizmor.sh/audits/#dangerous-triggers).
3. Cut the release containing PR5, sf-merge-gate.yml and the E2 pin
   change, only when every included change is intended for that version.
   Immutable releases were enabled on 2026-12-14, for new releases only.
   From then on each release is created as a draft, gets its kit assets
   attached and is then published; v0.7.1 is the exception and has no kit
   asset. See [releases and protection](../../../docs/ci.md#releases-and-protection).
4. Confirm Enterprise required-workflow enforcement. Before making the gate
   required, confirm P27's collaborator-permission read with the gate job's
   GITHUB_TOKEN in a scratch instance PR; otherwise CODEOWNER approvals are ignored.
5. Run `sf-bootstrap.sh rulesets --source-repo SOURCE --release-sha SHA --release-team SLUG`,
   review the dry-run, then repeat with `--apply`. The source owner's organization
   supplies both the notes-gate endpoint and the release team. Bootstrap resolves
   the newest main commit touching the notes workflow, verifies the reviewed blob
   and checks that the release contains it. It adopts same-named hand-applied
   rulesets; delete differently named hand-applied rulesets separately.
   Verify config/receipts/rulesets.json has gate_sha, source_repository_id and all
   five payload stems. The team slug is saved for subsequent runs.
   Run `sf-bootstrap.sh rulesets --check` and expect five match statuses.
   A `NOTICE org-merge-gate re-pinned from <old> to <new>` identifies a re-pin.
   Apply refreshes an outdated carve-out clearance only with clean old/head
   anchors, carved-out CODEOWNERS and complete old-pin history. Otherwise it
   names gate-clear. Republish the receipt in step 8; until then the monitor may
   latch the anchor and require the Owner's gate-clear afterwards.
6. Perform the endpoint-table acceptance checks: verify team membership; deny
   agent create/replace/delete of v* tags while the release actor can create a tag
   at a reviewed main commit; test forged release-notes-gate success after a real
   failure; retarget away from main during the run and back, requiring a reopen
   or push to re-evaluate.
7. Probe P2, P12 and P15 in a scratch instance PR. Record SF_OIDC_CLAIMS,
   SF_JOB_CONTEXT and SF_GATE_VERDICT plus path and referenced_workflows. Use an
   ops-bump test PR if SF_GATE_SELF is needed; it is absent on ordinary or latched
   runs. Read job_workflow_sha and event_name by hand from the run/token as P2
   describes. PR3's fallback takes the self SHA from rules readback.
   Run `sf-bootstrap.sh oidc-probe --gate-run RUN`, review, then repeat with
   `--apply` before adding the gate ref to workflow_refs.plan. The collector
   requires the private rulesets receipt and prior reusable-probe oidc.json,
   accepts exactly one matching claim and records job context as evidence only.
   Add the gate ref, run oidc-probe, approve, and collect with
   `oidc-probe --probe-run RUN --apply`. If a shape differs, stop; ops bumps need
   a CODEOWNER under the P2 fallback. Then run `trust --apply`.
8. Re-run `init --apply --machine-user LOGIN` once the receipt exists. It sets
   Actions workflow permissions read without PR approval and publishes the private
   rulesets receipt with the verified mode's CODEOWNERS in one bootstrap PR.
   The operator reviews and merges it, then repeats `init --apply`; this writes
   the first clearance once, or names gate-clear for an existing/deleted value and
   after a first write that failed or was interrupted. The carve-out needs the
   machine user to hold exactly the write role before this run.
   Until a valid config/receipts/rulesets.json reaches that repository tree,
   instance Azure logins refuse with merge-gate-missing even in operator-only
   mode.
9. Give the separate machine user a fine-grained token with Variables read-only,
   no Variables, Environments or Administration write. Its role stays write.
   Rotate any classic token and run P23: repository-variable PATCH and environment
   variable POST must both return 403. Until then treat its latch as advisory.
10. After a latch, mode mismatch or unrefreshable re-pin, run
    `sf-bootstrap.sh gate-clear` in dry-run, review commits and latch fields,
    then `--confirm <head> --apply` at the clean reviewed head.
11. Run live acceptance (h)'s four gate tests, P8 and P10 on a private scratch PR.
    Use `tools/sf-approve.py --repo OWNER/REPO --pr NUMBER --dry-run` after
    P2/P12/P15 and federation, then the same command with `--apply` instead of
    `--dry-run` as the machine user on a gate-verified bump. Record P15's exact run
    form; if neither accepted form appears, approval refuses and a CODEOWNER
    handles ops bumps. From then on agents approve only through sf-approve.py.
    Refresh ops evidence before merging; after an ops handoff or other ops evidence change, start a fresh pull_request event (close and reopen the PR, or push), because a re-run keeps the original event's base SHA.
