# Private deployment instance

This template is the starting point of a private instance repository. Use the operator bootstrap
described in `hosting/paperclip-hermes/bootstrap/README.md` in software-factory, and complete private
configuration outside the public checkout. Bootstrap verifies Enterprise reviewer gates before
enabling exact workflow federation.

## What init stages

`init` needs the source repository and the commit SHA of a published, non-prerelease `vX.Y.Z`
release of it, and refuses before any write without them. For example (dry-run first, then `--apply`):

```text
sf-bootstrap.sh init --operator-login <login> --org <org> --instance-repo <repo> --reviewer <login> --source-repo agenticcodingops/software-factory --release-sha <sha>
```

It resolves the release tag for that SHA, resolves it again immediately before staging, and then
copies the template into the bootstrap PR. In every caller it replaces the placeholder reference with
`<source>/.github/workflows/<file>` at the release SHA and its verified tag; in `renovate.json` it
replaces the placeholder preset with `github><source>//renovate/instance#<tag>`, the source repository
at its verified tag. Every reusable a caller pins, and the preset, must exist at the release SHA, or
init stages nothing: the callers come from the checkout init runs in, so run it from a checkout of
that release. Files that already exist in the instance are never overwritten, so re-running init
never retargets callers. The generated `.github/CODEOWNERS` lands in the same bootstrap PR; it is
not shipped here.

`AGENTS.md` tells AI agents how to work in the instance. It is guidance and enforces nothing.

## Configuration schemas

`schemas/` holds one JSON Schema (draft 7) for each configuration file:

| File | Schema |
|---|---|
| `bootstrap.json` | `schemas/bootstrap.schema.json` |
| `config/instance.tfvars.json` | `schemas/instance.tfvars.schema.json` |
| `config/host-<target>.tfvars.json` | `schemas/host.tfvars.schema.json` |
| `config/targets/<target>.json` | `schemas/target.schema.json` |

VS Code finds them through `.vscode/settings.json`
([VS Code: JSON schemas](https://code.visualstudio.com/docs/languages/json#_json-schemas-and-settings)).
Other editors can use the `$schema` key at the top of a file. No workflow reads that key.

A schema checks the form of each value, not the whole configuration: `ph-plan` and `ph-deploy` also
compare values with each other, with Azure and with GitHub. A key that a schema does not list is
accepted, because the workflows accept it too. So a misspelled optional key gets no warning.

## The ten callers

Each caller is a thin wrapper around one reusable workflow of the release: top-level
`permissions: {}`, one job `run` with the reusable workflow's permissions, and the dispatch inputs
passed through under the same names.
Schedules are cron expressions in UTC. The ADR's duty-window times are in the instance timezone, so
confirm the UTC times against it.

| Caller | Triggers |
|---|---|
| `ph-deploy.yml` | push to `main` touching `config/**` (except `config/receipts/**`) or the caller itself; dispatch |
| `ph-restore.yml` | dispatch (`phase` required: rebuild or restore) |
| `ph-vault-move.yml` | dispatch (`phase` required: fence, barrier-check, switch or verify) |
| `ph-teardown.yml` | dispatch (`mode` required: park, destroy or probe-device) |
| `ph-plan.yml` | pull requests touching `config/**` or `.github/**`; nightly at 06:00 UTC |
| `ph-tailnet-import.yml` | dispatch |
| `ph-move.yml` | dispatch (`phase` required) |
| `ph-rotate-age.yml` | dispatch (`target` and `fingerprint` required) |
| `ph-selftest.yml` | dispatch (`target` required) |
| `ph-host-monitor.yml` | every 15 minutes (UTC); dispatch |

The ops-plane callers (`ph-ops`, `ph-power`, `ph-cost-guard`, `ph-backup-verify`) are not shipped
here: bootstrap stages them per target, one job per target, when it federates that target.
An instance whose `ph-power` caller predates the `session` input keeps working, but its automatic
stops are not bound to their session until bootstrap is run again to restage the header for
CODEOWNER review (the ph-host-monitor Status issue says so).

## Importing the tailnet baseline

`ph-tailnet-import` pushes no branch and opens no pull request: its job holds `contents: read`
only. It reads the live tailnet policy and settings, proves with a second read-only plan that they
reproduce with no resource diff, and publishes the two baseline files with their SHA-256 hashes in
the run's job summary. The operator or an agent (the machine user) then opens the baseline PR from
that summary. Do this once the bootstrap is complete (including `tailscale --apply` and
`rulesets --apply`), and again after a break-glass console edit.

The tailnet operator is `tailnet_operator_login` in `config/instance.tfvars.json`: the operator's
Tailscale login as `name@domain` (for example `octocat@github`), not the bare GitHub login that
`bootstrap.json` `operator_login` holds. Import, plan, policy-lint and deploy refuse with
`instance-setting-missing` while it is absent or not of that form.

Merge `tailnet_operator_login` into `config/instance.tfvars.json` **before** you move the callers to
the first release that reads it (the one after v0.8.0): those workflows read it from the default
branch and refuse until it is there.

To change the operator later, use two pull requests: first the setting, then the policy that names
the new operator. `ph-plan` checks a policy against the setting on the default branch, so the policy
pull request passes only after the setting is merged. Between the two, `ph-deploy` refuses the old
policy and the live policy stays as it is.

1. Dispatch `ph-tailnet-import` on the default branch, from the Actions tab or with
   `gh workflow run ph-tailnet-import.yml --ref main`. A failed run publishes no files: fix the
   reason in its summary and run it again.
2. Open the successful run's summary. It starts with
   `Create branch sf/tailnet-import with exactly these two files`, then shows
   `config/tailnet/import.json` and `config/tailnet/policy.hujson`, each as a line
   `<path> SHA-256 <hex>` followed by a fenced block holding the file. The fence is three or more
   backticks, longer than any fence-like line inside the live policy, so a block ends only at a
   fence of the same length.
3. Create the branch in the instance repository itself, not a fork, from the current default
   branch:

   ```sh
   git fetch origin
   git switch -c sf/tailnet-import origin/main
   mkdir -p config/tailnet
   ```

4. Write each file with exactly the lines between its two fence lines: no fence lines, nothing
   added, trimmed or reformatted, ASCII only. The code block's copy button keeps the text. The
   summary always ends a block with a newline; `import.json` really ends with one, while
   `policy.hujson` ends with one only if the live policy does, which step 5 settles.
5. Commit, then check the committed bytes, not the working files, so line-ending conversion on
   checkout (`core.autocrlf` on Windows) cannot hide a difference:

   ```sh
   git add config/tailnet/import.json config/tailnet/policy.hujson
   git commit -m "chore(tailnet): import the live tailnet baseline"
   git show HEAD:config/tailnet/import.json | sha256sum
   git show HEAD:config/tailnet/policy.hujson | sha256sum
   git diff --name-only origin/main HEAD
   ```

   Each hash must equal the one on that file's summary line. A copy often gains or loses the final
   newline, so fix a mismatch from the committed blob, never from the working file: those commands
   work whatever line endings the checkout uses (`truncate` on a working file is not enough on
   Windows, because a file that ends in `\r\n` keeps a lone `\r`). If the policy hash differs, the
   live policy most likely has no final newline: remove it. If the `import.json` hash differs, make
   it end with exactly one newline. Run only the line for the file that differs:

   ```sh
   git show HEAD:config/tailnet/policy.hujson | perl -0777 -pe 's/\n\z//' > config/tailnet/policy.hujson
   git show HEAD:config/tailnet/import.json | perl -0777 -pe 's/\n*\z/\n/' > config/tailnet/import.json
   ```

   Then `git add` both files, `git commit --amend --no-edit`, and run the checks again. If a hash
   still differs, recreate that file from the summary. The last command must list only
   those two paths: `ph-plan` treats a PR as the baseline only when its head branch is
   `sf/tailnet-import` in this repository and it changes nothing else.
6. Push the branch (`git push origin sf/tailnet-import`) and open the PR to the default branch
   (`gh pr create --base main --head sf/tailnet-import`). The operator or the agent opens it. Like
   every `config/**` change it needs the approval of a CODEOWNER who is not its author: see
   [Review and merge](https://github.com/agenticcodingops/software-factory/blob/main/docs/operator/first-install.md#review-and-merge),
   also if you work alone.
7. `ph-plan` on the PR is the authority, not the hashes. It reads the live tailnet again, requires
   the PR's files to plan with no resource diff and runs policy-lint in report-only mode, listing
   findings without blocking. If the live policy or settings changed after the import run, or a
   byte differs, it fails: run `ph-tailnet-import` again and replace the branch's files. Merging
   the baseline applies nothing, grants nothing and joins no host.
8. The operator-reviewed hardening PR comes next (ADR 0001, "Tailscale", step 2). It must pass
   policy-lint in enforcing mode, and its approved apply must land, before any host joins the
   tailnet.

## Pushes that start a deploy

`ph-deploy.yml`'s push filter includes the caller itself, so two merges start a push deploy:

- A merged ph-deploy bump runs a push deploy of the default target at the new release.
- Merging the bootstrap PR starts a push ph-deploy run. On a fresh instance it refuses
  `default-target-missing` and raises one `push-target-ambiguous` alert; close the alert once
  understood. On an instance that already has a `default_target` (an init re-run staging a missing
  `ph-deploy.yml`), it is a production deploy of that target at the staged release, waiting for
  `production` approval: reject it unless intended. `init --apply` sets and reads back the
  `production` and `restore` reviewers before it stages any file, and opens no bootstrap PR if
  that readback fails, so this run always waits for a reviewer.

## Upgrades

Before upgrading from v0.8.0 or earlier, merge `tailnet_operator_login` first
([Importing the tailnet baseline](#importing-the-tailnet-baseline)).

`renovate.json` extends the instance preset at the release tag. Renovate proposes one grouped PR of
the nine production callers per release (major and non-major updates stay separate). It never moves
`ph-host-monitor.yml` or the ops-plane entries: those advance only through the deploy handoff manifest and its follow-up PR, and the merge
gate verifies a monitor ref only at an ops SHA that has already been handed off.
Do not merge this PR before step 2 of [Install a later release](https://github.com/agenticcodingops/software-factory/blob/main/docs/operator/upgrade.md)
is done: until then Azure refuses the sign-in of the new release.

Renovate does not update `schemas/`, `.vscode/settings.json` or `AGENTS.md`. After an upgrade, copy
them from `templates/instance/` at the new release tag. It does not add a new input to `.github/workflows/ph-deploy.yml` either,
such as `vm_size`: add it by hand, and only when the upgrade is finished
([steps](https://github.com/agenticcodingops/software-factory/blob/main/docs/operator/first-deploy.md#add-the-input-to-an-existing-installation)).

## Optional bot review

`optional/claude.yml` is inactive where it is. To enable it:

1. Copy it to `.github/workflows/claude.yml` through a CODEOWNER-reviewed pull request.
2. Set the repository variable `SF_CLAUDE_ACTORS` to a JSON array of logins, for example
   `["<login>"]`. A JSON string or any other value is refused, and unset the job never runs.
3. Optionally set `SF_CLAUDE_COMMENT_ACTORS`, also a JSON array, to admit more comment authors
   (for example review bots in the `[bot]` form the action matches against).
4. Add the `CLAUDE_CODE_OAUTH_TOKEN` repository secret.

A run starts when a listed account writes `/claude` as a word in a comment, review or issue on an
issue or PR that a listed account opened (the `if:` gate is a substring pre-filter, so `/claude`
inside a path starts a job that ends without acting). The two settings do different jobs. The `if:` gate keeps issue and PR
bodies by other authors out of the run and stops other actors from starting runs. The comment filter
(`SF_CLAUDE_COMMENT_ACTORS`, or `SF_CLAUDE_ACTORS` when it is unset, not an array or an empty list)
keeps other users' comments out of the run's context; a filter that names no login fails the job,
because the action reads an empty filter as every comment.

## Forks

The callers can point at a fork as `--source-repo`. A new host then installs and fetches its kit from that
fork, which must be public and publish its own releases. A host keeps the repository it was created with: a
workflow of another repository refuses it with `source-mismatch`.

The merge gate, the monitor's write gate, the caller parser and the Renovate instance preset still
recognise only agenticcodingops/software-factory, and fail closed on a fork:

- Run bootstrap `rulesets` with `--external-source`, also when you own the fork. Without it, the merge gate
  is a required check that refuses every pull request of the instance, and nobody can bypass it.
- The Renovate rules for the pinned release do not apply. Every bump needs a CODEOWNER approval, and `ph-plan`
  reports it as `group-squat-suspect` and fails; the rulesets do not require `ph-plan`.
- The monitor only reports.
