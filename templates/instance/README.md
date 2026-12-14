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
| `ph-teardown.yml` | dispatch (`mode` required: park or destroy) |
| `ph-plan.yml` | pull requests touching `config/**` or `.github/**`; nightly at 06:00 UTC |
| `ph-tailnet-import.yml` | dispatch |
| `ph-move.yml` | dispatch (`phase` required) |
| `ph-rotate-age.yml` | dispatch (`target` and `fingerprint` required) |
| `ph-selftest.yml` | dispatch (`target` required) |
| `ph-host-monitor.yml` | every 15 minutes (UTC); dispatch |

The ops-plane callers (`ph-ops`, `ph-power`, `ph-cost-guard`, `ph-backup-verify`) are not shipped
here: bootstrap stages them per target, one job per target, when it federates that target.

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

`renovate.json` extends the instance preset at the release tag. Renovate proposes one grouped PR of
the nine production callers per release (major and non-major updates stay separate). It never moves
`ph-host-monitor.yml` or the ops-plane entries: those advance only through the deploy handoff manifest and its follow-up PR, and the merge
gate verifies a monitor ref only at an ops SHA that has already been handed off.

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

The callers can point at a fork as `--source-repo`, but the merge gate, the monitor's write gate,
the caller parser and the Renovate instance preset recognise only agenticcodingops/software-factory.
An instance on a fork therefore gets CODEOWNER-only bumps and a monitor that only reports: it fails
closed.
