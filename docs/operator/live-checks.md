# Live checks for the first install and its first upgrades

These checks prove, on real Azure and Tailscale, behaviour that the repository's tests can only
fake. Do them during and after the [first install](first-install.md). Each check ends with a
**Report back** box: send exactly what it asks for.

Placeholders are the ones in [Values you will use](first-install.md#values-you-will-use). Two
more:

- `<vm-id>`: the VM's resource ID. Get it with
  `az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[0].id" -o tsv`.
- `<host-dns-name>`: the host's MagicDNS name, for example `<target>.<tailnet>.ts.net`. It is on
  the Machines page of the Tailscale admin console (the machine tagged `tag:pcpilot`).

## Q-D: tailnet policy read-back

**What it proves.** Before the host joins, `ph-deploy` runs a second tailnet plan that it never
applies, and compares the policy Tailscale returns with the policy it linted. In the default mode
(`bytes`) the SHA-256 of the live policy text must equal the SHA-256 of
`config/tailnet/policy.hujson` on `main`. If Tailscale provider 0.30.0 rewrites the HuJSON (for
example drops comments or reformats it), the hashes differ and the run stops. That is what this
check finds out.

**Where it appears.** In the first-install `ph-deploy` run ([B3](first-deploy.md#b3-read-the-log)), in the `deploy` job, step
`sf-workflow.py deploy`, and in the job summary:

1. Right after `tailnet applied`.
2. Again right before `join-tailnet policy receipt written`.

Steps:

1. Open the first-install run log and search for `tailnet policy`.
2. Expected (pass): two lines, each exactly `tailnet policy verified (bytes)`.
3. Fail: a line

   ```text
   refused: refused: tailnet-policy-unverified: the tailnet policy read back from Tailscale does not match the linted policy on main; re-run the approved workflow (resumable)
   ```

   and an open issue `deploy-failed: <target>`.
4. On a fail, **stop**. Do not rerun the deploy, even though the message says it is resumable: a
   provider that rewrites the policy fails the same way every time. The fix is a reviewed PR to
   the public repository that sets `ACL_READBACK = "noop-and-committed-hash"` in
   `hosting/paperclip-hermes/tools/sfwf/deploy.py` and a new release. Leave the VM as it is; the
   install resumes at the join after that release.
5. Also note which of the two places failed: after `tailnet applied` (before the host was
   created) or before the join receipt (after the host was created).

> **Report back (Q-D):** pass or fail; the run URL; both `tailnet policy` lines or the
> `refused:` line exactly as printed; if failed, whether the line came after `tailnet applied` or
> after `recipient pin:`.

## Live test (c): install, finalize, upgrade, rollback

**What it proves.** The whole release cycle on one real host: the first install through the
join, the finalize of an install, an upgrade, a rollback inside the 24-hour recovery window, a
rollback attempt after it, and the finalize of an upgrade (recovery-tag removal and journal
completion).

**What you need.** Two published releases of `<source-repo>`: `R1` (the one you installed) and a
later one `R2`, each with its tag and full commit SHA (`git rev-parse '<tag>^{commit}'`). If no
later release exists yet, do C1 only and report.

**How you choose the release a run uses.** A `ph-deploy` run executes the code at the SHA the
instance's `.github/workflows/ph-deploy.yml` caller pins on `main`. To run at another release,
change that caller's one `uses:` line through a reviewed PR, keeping its exact form:

```text
    uses: <source-repo>/.github/workflows/ph-deploy.yml@<sha> # <tag>
```

Each merge of such a PR also starts a push run of `ph-deploy` that stops with
`default-target-missing` (because `default_target` is unset); close its alert issue. Then dispatch
the run you want by hand.

The order below is deliberate. A finalize removes the recovery tags, after which no rollback is
possible, so the rollbacks come before the last finalize. It follows `decide`, `rollback` and
`finalize` in `hosting/paperclip-hermes/tools/sfwf/deploy.py`:

- A run at R1 while `sf-recovery-sha` is R1 is a rollback (C3). Before the deadline it rolls
  back and removes the recovery tags; after `sf-recovery-until` it refuses `recovery-expired`
  before touching the VM (C4).
- After C3 the host's journal is `rolled-back`, a resolved phase, so the next run at R2 is a new
  upgrade (C4).
- `finalize_handoff` runs only at `sf-approved-sha`, and only once the four ops callers on
  `main` are at that SHA (C5). Removing the recovery tags is allowed after the deadline, because
  it only removes authority.
- `trust` treats a SHA as approved only while it is `sf-approved-sha` or an unexpired
  `sf-recovery-sha` on the VM. That is why C5 removes the R1 ops refs after the window.

### C1. Finalize the first install

Do this after [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step).

1. Dispatch:

   ```sh
   gh workflow run ph-deploy.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f finalize_handoff=true
   ```

2. Approve the `production` review.
3. Expected log, after the guard lines: `mode: finalize`,
   `finalize_handoff: callers and host verified`, `finalize_handoff: complete`. There is no
   `tags:` line and no `journal:` line, because a first install has no recovery tags and no
   upgrade journal. The `owner-trust-step: <target>` issue is closed.
4. Dispatch the same command again. Expected: the same three lines (a clean no-op).

| Refusal | Meaning |
| --- | --- |
| `handoff-unresolved` | the four ops callers on `main` are not all at `sf-approved-sha`: finish B6 |
| `finalize-unverified` | the host is unhealthy, its status is unreadable, or the agent's current kit is not `sf-approved-sha` |

> **Report back (C1):** both run URLs and their `mode:` and `finalize_handoff:` lines.

### C2. Upgrade to R2

1. Authorize R2 for deploy: add `phDeployR2` entries for `ph-deploy.yml@<R2-sha>` under both
   `deploy` and `mint` in `workflow_refs`. Keep every R1 entry: the rollback in C3 runs at R1.
2. Repeat [A6](first-install.md#a6-probe-the-workflow-refs-oidc-probe), then the `trust --apply`
   command of [A8](first-install.md#a8-create-the-vault-and-identities-trust), then [A10](first-install.md#a10-federate-tailscale-tailscale) steps 4-5 (a new Tailscale API token) so that
   `sf-production-phDeployR2` exists in `config/tailnet/federation.json`. Commit and merge the
   changed files.
3. Open a PR that changes the `ph-deploy` caller to R2. Merge it.
4. Dispatch `ph-deploy` with `-f target=<target>` and approve it.
5. Expected log: `mode: upgrade`, `backup credential delivered`, `pre-upgrade backup: ok`,
   `tailnet applied`, `host applied`, `health: healthy`, `port scan: no open port`,
   `tags: sf-recovery-sha, sf-recovery-until and sf-approved-sha published`, the
   `SF_HANDOFF_MANIFEST=` line and `handoff manifest emitted; owner-trust-step raised`.
6. Read the tags:

   ```sh
   az tag list --resource-id <vm-id> --query properties.tags -o json
   ```

   Expected: `sf-approved-sha` = R2, `sf-recovery-sha` = R1, `sf-recovery-until` about 24 hours
   after the run. Write down `sf-recovery-until`.

**Do not hand off the ops callers for R2 yet.** The rollback in C3 needs them to stay at R1.

> **Report back (C2):** the run URL, its `mode:` and `tags:` lines, and the three tag values.

### C3. Roll back inside the recovery window

Do this before the `sf-recovery-until` time from C2. Do [Q-C](#q-c-only-the-recovery-tags-are-removed)
during this run.

1. Take the Q-C "before" snapshot.
2. Open a PR that changes the `ph-deploy` caller back to R1. Merge it.
3. Dispatch `ph-deploy` with `-f target=<target>` (no `finalize_handoff`) and approve it.
4. Expected log: `mode: rollback`, `rollback: sf-approved-sha restored to the recovery SHA`,
   `tags: sf-recovery-sha and sf-recovery-until removed`, `rollback: complete`.
5. Take the Q-C "after" snapshot. Expected: `sf-approved-sha` = R1 and no recovery tags.

| Refusal | Meaning |
| --- | --- |
| `recovery-expired` | the window had already passed: go on to C4 instead |
| `rollback-failed` | `sfctl rollback` did not return a healthy host, or the host was unhealthy before the tag removal; the recovery tags are kept; report it |
| `rollback-handoff-pending` | the R2 ops handoff had been merged; follow the bootstrap README "Deploy handoff", rollback end states |

> **Report back (C3):** the run URL, its `mode:`, `rollback:` and `tags:` lines, and the Q-C
> result.

### C4. Upgrade again and try a rollback after the window

1. Open a PR that changes the `ph-deploy` caller to R2. Merge it.
2. Dispatch `ph-deploy` with `-f target=<target>` and approve it. Expected: as in C2 step 5.
   Write down the new `sf-recovery-until` and this run's ID (you need it in C5).
3. Wait until `sf-recovery-until` has passed. Do not hand off the ops callers meanwhile. While
   you wait, the monitor and `ph-ops` raise handoff and SHA-mismatch alerts for this target, and
   `ph-ops` may only stop the VM: that is expected. Note the alert titles.
4. Open a PR that changes the `ph-deploy` caller to R1. Merge it.
5. Dispatch `ph-deploy` with `-f target=<target>` and approve it.
6. Expected: after the guard lines,
   `refused: refused: recovery-expired: no indefinite recovery authorization`. The run stops
   before it touches the VM: no `mode:` line, no `sfctl rollback`, and the tags are unchanged.

> **Report back (C4):** both run URLs, the upgrade's `tags:` line, the `sf-recovery-until` value
> and the time of the rollback dispatch, and the `refused:` line.

### C5. Finalize the upgrade

1. Open a PR that changes the `ph-deploy` caller to R2. Merge it.
2. Do the owner trust step for R2: in `workflow_refs.ops`, add the four ops refs at R2 and remove
   the four at R1. After the window, `trust` refuses `Stale ops SHAs` while the R1 entries stay,
   and lists the exact entries to remove. Repeat [A6](first-install.md#a6-probe-the-workflow-refs-oidc-probe), then `trust --apply`.

   Expected: four lines
   `Preserving existing <target>/<workflow> caller <R1 ref> for reviewed deployment handoff`,
   then `Static caller changes staged in the private instance directory; submit them for CODEOWNER review.`
   `trust` prints that last line on every run that reaches caller staging, even when it staged
   nothing (`ops_callers` in `bootstrap.py`). It leaves an existing entry for the target as it
   is, so the four callers stay at R1 (the handoff in step 4 moves them). It writes a caller file
   only when that file's header is out of date, and then also prints
   `<caller> header restaged for CODEOWNER review`; commit any such file in step 3. Otherwise
   `git status` shows no change under `.github/`. The ops logins at R1 stop working until the
   handoff merges, because R1 is no longer in `workflow_refs.ops`.
3. Commit and merge the configuration change.
4. Hand off the callers, from the public checkout:

   ```sh
   python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo <org>/<instance-repo> --run-id <C4 upgrade run-id>
   python3 hosting/paperclip-hermes/tools/sf-handoff.py handoff --repo <org>/<instance-repo> --run-id <C4 upgrade run-id> --apply
   ```

   Expected: `CHECK manifest ok`, `CHECK target ok`, `CHECK tag ok`, `CHECK recomputed ok`, then
   `PR <number> <url>` for branch `sf/ops-ref-<target>-<R2-sha>`. Another account approves it
   (the account that pushed cannot); merge it.
5. Move the monitor the same way:

   ```sh
   python3 hosting/paperclip-hermes/tools/sf-handoff.py monitor --repo <org>/<instance-repo> --target <target> --apply
   ```

   Review and merge its PR.
6. Take the Q-C "before" snapshot.
7. Dispatch with `-f target=<target> -f finalize_handoff=true` and approve it.
8. Expected log: `mode: finalize`, `finalize_handoff: callers and host verified`,
   `tags: sf-recovery-sha and sf-recovery-until removed`, `journal: upgrade to <R2-sha> complete`,
   `finalize_handoff: complete`. The `owner-trust-step: <target>` issues are closed.
9. Take the Q-C "after" snapshot. Expected: `sf-approved-sha` = R2, no recovery tags.
10. Dispatch the same finalize again. Expected: `mode: finalize`,
    `finalize_handoff: callers and host verified` and `finalize_handoff: complete`, with no
    `tags:` or `journal:` line.

| Refusal | Meaning |
| --- | --- |
| `handoff-unresolved` | the four ops callers on `main` are not all at R2: finish steps 4-5 |
| `tags-changed` | a caller entry or a tag changed while the run waited; dispatch again |
| `finalize-unverified` | the host is unhealthy or the journal does not match; report it |
| `deploy-failed` with `journal completion failed` | the tags are gone but the journal is not complete; dispatch finalize again once the host is healthy |

> **Report back (C5):** the handoff and monitor PR URLs, the finalize run URLs, every `tags:`,
> `journal:` and `finalize_handoff:` line, and the Q-C result.

## Q-C: only the recovery tags are removed

**What it proves.** `ph-deploy` removes `sf-recovery-sha` and `sf-recovery-until` with
`az tag update --operation Delete --tags <name>=<value>`. The workflow already checks that both
keys are gone afterwards; this check confirms that Azure deleted **nothing else** from the VM.

Do it during C3 (rollback) and C5 (finalize).

1. Before you dispatch, save the tags:

   ```sh
   az tag list --resource-id <vm-id> --query properties.tags -o json > tags-before.json
   ```

2. After the run succeeds, save them again:

   ```sh
   az tag list --resource-id <vm-id> --query properties.tags -o json > tags-after.json
   ```

3. Compare:

   ```sh
   diff <(jq -S . tags-before.json) <(jq -S . tags-after.json)
   ```

4. Expected differences, and only these:
   - `sf-recovery-sha` and `sf-recovery-until` are gone;
   - `sf-maintenance-until` may have a new value (every run sets and then lapses it);
   - in a rollback, `sf-approved-sha` changes from R2 to R1.

   Every other key, and its value, is identical.
5. Optional cross-check in the Azure portal: open the VM, then **Tags**.

> **Report back (Q-C):** the `diff` output for each run (tag values are SHAs and dates, not
> secrets), and pass or fail.

## Data-disk free space

**Why.** Every upgrade leaves a local rollback point under `/data/rollback` and nothing prunes
them yet. An upgrade needs free space of 2.2 times the application volumes (plus a database
dump) on the data disk, or the kit refuses it with
`Insufficient free space: require twice volumes plus dump estimate, plus 10 percent`.

Check after the first install and after every upgrade:

1. Connect over the tailnet (Tailscale SSH in check mode may ask you to sign in again in the
   browser):

   ```sh
   tailscale ssh admin@<host-dns-name> df -h /data
   tailscale ssh admin@<host-dns-name> sudo du -sh /data/docker/volumes /data/rollback
   ```

2. Read `Size`, `Used`, `Avail` and `Use%` for `/data`, and the two `du` totals.
3. Report a problem when either holds:
   - `Use%` is 70% or more (the kit's capacity limit for disks);
   - `Avail` is less than 2.2 times the `/data/docker/volumes` total.

Do not delete anything under `/data/rollback` while an upgrade is not finalized.

> **Report back (disk):** the `df` line and the two `du` lines, after the first install and after
> each upgrade, and whether a threshold was crossed.
