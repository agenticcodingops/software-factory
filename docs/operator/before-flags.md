# Features that are switched off

**You need nothing on this page to install or run the server.** Three features are in the code of this release, but a constant in the
code switches them off. You cannot turn them on with a setting. That needs a reviewed pull request to the public repository and a new
release. Until then, do this instead:

| What does not work yet | What the workflow says | What you do instead |
| --- | --- | --- |
| Restores by a workflow, the check after a move of the vault, and drill restores | `restore-fetch-unavailable` | [Restore by hand](restore.md) |
| Bringing back a server that was rebuilt and restored: it gets no `sf-approved-sha` | `ph-deploy` refuses `restore-required` | [Make a replacement server](restore.md#cases-1-and-2-make-a-replacement-server) |
| Deleting the server's device in Tailscale when you remove the server | `operator-pending` | [Delete the device by hand](teardown.md#delete-the-tailnet-device-by-hand) |

If this is all that you wanted to know, you can stop here.

## For maintainers: before a feature is switched on

Each feature needs decisions and checks by an operator first. **Nobody has done these checks on a real server yet.**

| Flag (file under `hosting/paperclip-hermes/tools/sfwf/`) | Issue |
| --- | --- |
| [`restore.STAGED_FETCH`](#123-staged_fetch) (`restore.py`) | #123 |
| [`deploy.REAUTHORIZE_RESTORED`](#124-reauthorize_restored) (`deploy.py`) | #124 |
| [`teardown.DEVICE_DELETE`](#125-device_delete) (`teardown.py`) | #125 |

The words in `<...>` are your own values: see [Values you will use](first-install.md#values-you-will-use) and
[Words that all pages use](README.md#words-that-all-pages-use).

## #123: `STAGED_FETCH`

When on, a restore gives the host a read-only, one-hour SAS for **one** blob in the staging
account (`<prefix>staging`, container `restore-staging`, name `restore/<name>`). The host
downloads that ciphertext into `/data/restore-staged`, checks its SHA-256 and restores from it.
Today the read SAS never reaches the host. Three things come first.

### Decision 1: accept the read SAS on the host

Decide whether you accept that a one-hour, single-blob, read-only SAS reaches the host. It reads
only ciphertext; the key that decrypts it is delivered separately.

> **Report back (#123 decision 1)** ([without private names](README.md#how-to-report)): accept or reject.

### Q-E: the SAS that the workflow signs

There is no probe to run. The workflow does not use `az storage blob generate-sas`: the Azure CLI signs
with a newer service version, and the host accepts only `2023-11-03`. The workflow signs the SAS itself
at that version (`_sign_delegation_sas` in `hosting/paperclip-hermes/tools/sfwf/azure.py`), with a key
that it gets from Azure Storage. So a SAS that you make with your own `az` proves nothing here.

The same code signs two forms:

- **The container form**, for the host's backups. Your first install proves it: the host accepts the SAS
  before it joins, and the first backup uses it. A run that printed `installation complete` did both.
- **The blob form**, for a staged restore. Tests compare its signature with a known value and pass it to
  the host's own check. Azure Storage itself has not accepted one yet: the first staged restore, after
  the flag is on, proves that, and the rights of the restore identity.

> **Report back (Q-E)** ([without private names](README.md#how-to-report)): the date and time of the first-install run that printed `installation complete`.

### Check: `/data/restore-staged` on the host

The host writes the download into `/data/restore-staged`, which the kit creates root-owned with
mode 0700. It refuses unless every directory above it is root-owned and not writable by group or
others, and it needs free space of three times the archive size.

1. Check the data mount is the labelled disk:

   ```sh
   tailscale ssh admin@<host-dns-name> findmnt /data
   tailscale ssh admin@<host-dns-name> sudo blkid -L sf-data
   ```

   Expected: `/data` is mounted from the device that `blkid -L sf-data` prints.
2. Check ownership and mode of `/` and `/data`:

   ```sh
   tailscale ssh admin@<host-dns-name> stat -c '%n %U %a' / /data
   ```

   Expected: both owned by `root`, and no group or other write bit (for example `755`).
3. Check whether `/data/restore-staged` already exists:
   `tailscale ssh admin@<host-dns-name> sudo stat -c '%n %U %a' /data/restore-staged`.
   Expected: absent, or `root 700`.
4. Check the free space on the host's data disk, where the archive will be staged:

   ```sh
   tailscale ssh admin@<host-dns-name> df -h /data
   ```

   Compare `Avail` with three times your largest backup archive (its size is in the `backups`
   container of `<prefix>backups`). Report a problem when `Avail` is smaller.

> **Report back (#123 data mount)** ([without private names](README.md#how-to-report)): the outputs of steps 1-4.

### After a restore: which kit runs, and messaging

You decide nothing here. The restore puts the restored secrets into the installed kit, starts the
services from it and empties `/opt/software-factory/restored`. The restored apps use the new
host's own tailnet name. If a restore run fails, dispatch the same restore again: it continues
where it is safe to, or tells you what to clear first. Messaging stays off until the run
was told to unfence it. A restore refuses `restore-activate-unsupported` when the kit that made
the backup is too old to do this.

Then a reviewed PR sets `restore.STAGED_FETCH = True`.

## #124: `REAUTHORIZE_RESTORED`

When on, `ph-deploy` may write `sf-approved-sha` on a VM that `ph-restore` rebuilt and restored,
at the release that **all four** ops caller entries on `main` name for that target
(`ph-ops.yml`, `ph-power.yml`, `ph-cost-guard.yml`, `ph-backup-verify.yml`). It writes no
recovery tags, emits no manifest and needs no owner trust step. So approving this flag means: a
CODEOWNER-reviewed caller change on `main` is enough approval to re-authorize a restored host.

To see what those entries name today:

```sh
for f in ph-ops ph-power ph-cost-guard ph-backup-verify; do
  gh api "repos/<org>/<instance-repo>/contents/.github/workflows/$f.yml?ref=main" \
    -H "Accept: application/vnd.github.raw" | grep -A15 "target-<target>:" | grep -m1 "uses:"
done
```

Expected: four lines, each `uses: <source-repo>/.github/workflows/<file>@<sha> # <tag>` with the
same `<sha>`. A re-authorization refuses `reauthorize-release-mismatch` unless all four name the
SHA of the `ph-deploy` caller that runs it.

### Keep the four entries until the re-authorization is complete

This applies once the flag is on. From the first `ph-deploy` run that re-authorizes the host until a run
prints `re-authorization complete`, do not move the four entries or the `ph-deploy` caller to another release. If
the run stops, dispatch `ph-deploy` again at the same release: it continues.

If the entries did move from release A to release B in between, both releases can refuse:

| Run | Refusal |
| --- | --- |
| release A | `reauthorize-release-mismatch`: `main` no longer names A |
| release B | `previous-upgrade-unresolved`: the host still has A's unfinished upgrade |

The host stays as it is, and nothing is approved. To recover:

1. Open a PR that sets the four entries and the `ph-deploy` caller back to release A: the same `@<sha>` and
   `# <tag>` as before. [Review and merge](first-install.md#review-and-merge) it.
2. Dispatch `ph-deploy` for the target and approve it. Expected: it ends with `re-authorization complete`.
3. Only then move to release B, as a normal [upgrade](upgrade.md): the `ph-deploy` caller first, the
   four entries at the handoff.

> **Report back (#124)** ([without private names](README.md#how-to-report)): approve or reject main's four caller entries as the approval source.

Then a reviewed PR sets `deploy.REAUTHORIZE_RESTORED = True`.

## #125: `DEVICE_DELETE`

When on, a destroy deletes the host's recorded tailnet node through the Tailscale API, using the
production federated identity (tag `tag:pc-deployer`). Probe Q-F must pass under that
production credential first. It has three parts.

### Q-F part 1: the token exchange and the device checks

`ph-teardown` has a mode for this, `probe-device`. It runs under the identity that a destroy uses (the
`sf-production-phTeardownR1` entry in `config/tailnet/federation.json`), and it changes nothing: it
exchanges the job's GitHub token for a Tailscale token, reads each recorded device of the target, and compares it.
Run it after the first install printed `tailnet node: recorded`, while the VM exists. The VM may be stopped.

If your instance was created by an older release, its caller does not offer this mode, and GitHub refuses the dispatch. Add
`- probe-device` under `options:` in `.github/workflows/ph-teardown.yml` in a reviewed PR first. Everything else works without it.

1. Dispatch it. `<target-rg>` is the target's resource group:

   ```sh
   gh workflow run ph-teardown.yml --repo <org>/<instance-repo> --ref main \
     -f target=<target> -f mode=probe-device -f confirm=<target-rg>
   ```

2. Approve the `production` review of the `host` job.
3. Expected log:
   - `token exchange: HTTP 200; fields: access_token, ...`
   - `node 1 (the live VM): HTTP 200; nodeId: true; name: true; hostname: true; tag:pcpilot: true; target name: true`
   - `tailnet probe: passed; nothing was changed, and the right to delete was not tested`

   A rebuilt VM can print one more `node` line for each earlier VM. `HTTP 404` on such a line is fine: that device is
   gone. The probe passes on the live VM's line alone. If an earlier line has any other status or a `false`, report it
   too: a destroy would then delete no device.

What each check compares:

| Check | The live device must have |
| --- | --- |
| `nodeId` | the recorded node ID |
| `name` | the recorded DNS name |
| `hostname` | the host's `name` from `config/host-<target>.tfvars.json` |
| `tag:pcpilot` | this tag |
| `target name` | a DNS name that starts with that same `name`, with or without a number that Tailscale added |

A destroy makes the same checks before it deletes a device. When one fails, it deletes no device and leaves
them to you.

| Line | What to do |
| --- | --- |
| `refused: ... tailnet-probe-inconclusive` | no VM exists, or it has no node record. Run the probe after an install that printed `tailnet node: recorded` |
| `refused: ... tailnet-probe-failed` | keep `DEVICE_DELETE` off, and report the lines above it |

> **Report back (Q-F part 1)** ([without private names](README.md#how-to-report)): the date and time of the run, and the `token exchange`, `node` and `tailnet probe` lines. They never
> contain a token.

### Q-F part 2: the right to delete

No probe tests this, because a test would have to delete a device. Your tailnet policy gives
`tag:pc-deployer` ownership of `tag:pcpilot`, which should be enough. The first destroy after the flag is on is the first
real delete. If Tailscale refuses it, the destroy still succeeds: it reports the device as `operator-pending`
with `delete-refused`, and you [delete it by hand](teardown.md#delete-the-tailnet-device-by-hand).

> **Report back (Q-F part 2)** ([without private names](README.md#how-to-report)): nothing before the flag is on. After the first destroy, its `tailnet device:` line.

### Q-F part 3: `tailscale status --json` fields

The kit records the node from `Self.ID` and `Self.DNSName` after the join. Check them on the
live host:

```sh
tailscale ssh admin@<host-dns-name> tailscale status --json | jq '.Self | {ID, DNSName}'
```

Expected: an `ID` of letters, digits, `_` and `-`, and a `DNSName` ending in `.ts.net.`.

If the first install printed `tailnet node: recorded`, compare them with the stored record. Skip
this for a VM that was rebuilt since: it has a new `<vm-guid>`, and no record until `ph-deploy`
re-authorizes it, which needs `REAUTHORIZE_RESTORED`. If
you moved the vault, skip it too and say so in the report: the record then has another account and
path. Get
`<vm-guid>` first, then read the record (your login needs Storage Blob Data Reader on the account):

```sh
az vm list --resource-group <target-rg> --subscription <target-subscription-id> --query "[].vmId" -o tsv
az storage blob download --account-name <prefix>backups --container-name backups \
  --name receipts/<target>/tailnet-node-<vm-guid>.json --auth-mode login --file tailnet-node.json
jq '{node_id, dns_name}' tailnet-node.json
```

Expected: `node_id` equals `ID`, and `dns_name` equals `DNSName` without its trailing dot.

> **Report back (Q-F part 3)** ([without private names](README.md#how-to-report)): both `jq` outputs and the first install's `tailnet node:` line.

Then a reviewed PR sets `teardown.DEVICE_DELETE = True`. Until then, and for a rebuilt VM
that has no node record, delete devices by hand as in [Remove the server](teardown.md#delete-the-tailnet-device-by-hand).

**Next:** [See all the steps](README.md#later)
