# Later: before a flag is turned on

**None of this is needed for the first install.** Release v0.9.0 ships three features switched
off by a module constant. Each is turned on only by a reviewed PR to the public repository and a
new release, after the operator steps below. Until then the related workflows stop with a named
refusal, and you do the manual alternative.

| Flag (file under `hosting/paperclip-hermes/tools/sfwf/`) | Issue | What stays off |
| --- | --- | --- |
| `restore.STAGED_FETCH` (`restore.py`) | #123 | restores, vault-move verify and drill restores stop with `restore-fetch-unavailable` |
| `deploy.REAUTHORIZE_RESTORED` (`deploy.py`) | #124 | a rebuilt and restored VM gets no `sf-approved-sha`; `ph-deploy` refuses `restore-required` |
| `teardown.DEVICE_DELETE` (`teardown.py`) | #125 | teardown leaves the tailnet device to you (`operator-pending`) |

Placeholders are the ones in [Values you will use](first-install.md#values-you-will-use).

## #123: `STAGED_FETCH`

When on, a restore gives the host a read-only, one-hour SAS for **one** blob in the staging
account (`<prefix>staging`, container `restore-staging`, name `restore/<name>`). The host
downloads that ciphertext into `/data/restore-staged`, checks its SHA-256 and restores from it.
Today the read SAS never reaches the host. Three things come first.

### Decision 1: accept the read SAS on the host

Decide whether you accept that a one-hour, single-blob, read-only SAS reaches the host. It reads
only ciphertext; the key that decrypts it is delivered separately.

> **Report back (#123 decision 1):** accept or reject.

### Probe Q-E: the SAS the workflow will mint

The workflow runs this command as the restore identity:

```sh
az storage blob generate-sas --account-name <prefix>staging --container-name restore-staging \
  --name restore/<name> --auth-mode login --as-user --https-only --permissions r \
  --expiry <UTC time at most 1 hour ahead, as YYYY-MM-DDTHH:MMZ> -o tsv
```

Run this probe under **your own** `az login`; it can be run no other way in this release. The
command above is `azure.blob_read_sas` in `hosting/paperclip-hermes/tools/sfwf/azure.py`, and its
only caller, `restore.py`, uses it only while `STAGED_FETCH` is on. With the flag off, `ph-restore`
refuses `restore-fetch-unavailable` before it mints any SAS, so no workflow runs this
command, and the restore identity is a managed identity you cannot sign in as from your machine.
The probe therefore proves the SAS fields that the `az` CLI produces for this command, not the
restore identity's rights; the workflow's own run proves those once the flag is on. Your login
needs the right to get a user delegation key on `<prefix>staging`
(`Microsoft.Storage/storageAccounts/blobServices/generateUserDelegationKey/action`): the Owner
role on the vault subscription from the prerequisites includes it, and so does Storage Blob
Delegator.

1. Use a probe name of the required form, for example `restore/probe-1-1`. The blob need not
   exist.
2. Run the command above. It prints a SAS query string. **It is a credential for one hour: do
   not paste it anywhere.**
3. Check its fields locally, without printing the signature:

   ```sh
   SAS='<paste the output here, in your terminal only>'
   printf '%s\n' "$SAS" | tr '&' '\n' | grep -v '^sig=' | sort
   unset SAS
   ```

4. Expected: `sv=2023-11-03`, `skv=2023-11-03`, `sr=b`, `sp=r`, `spr=https`, `sks=b`, an `se=`
   at most one hour ahead, and `skoid=`, `sktid=` GUIDs. The host refuses any other `sv`.

> **Report back (Q-E):** `az version` output, and the sorted field list without `sig`.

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

> **Report back (#123 data mount):** the outputs of steps 1-4.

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

> **Report back (#124):** approve or reject main's four caller entries as the approval source.

Then a reviewed PR sets `deploy.REAUTHORIZE_RESTORED = True`.

## #125: `DEVICE_DELETE`

When on, a destroy deletes the host's recorded tailnet node through the Tailscale API, using the
production federated identity (tag `tag:pc-deployer`). Probe Q-F must pass under that
production credential first. It has three parts.

### Q-F part 1: the token exchange

The helper exchanges the job's GitHub OIDC token for a Tailscale access token:
`POST https://api.tailscale.com/api/v2/oauth/token-exchange` with form fields `client_id` (the
`client_id` of the `sf-production-...` entry in `config/tailnet/federation.json`) and `jwt` (the
OIDC token, audience = that entry's `audience`). The response must be JSON with an
`access_token`.

**Blocked: not runnable yet.** No workflow in this release runs this exchange on its own: the
helper (`hosting/paperclip-hermes/tools/sfwf/tailscale.py`) is called only from
`teardown.delete_device`, which returns at once while `DEVICE_DELETE` is off, and the GitHub OIDC
token it needs exists only inside a `production` job of the instance. No probe workflow exists,
and issue #125 (flip `DEVICE_DELETE`) requires Q-F first but does not add one. A probe needs a
reviewed change to the public repository first. Until then, the first deploy gives partial
evidence: its `tailnet applied` line shows that the `sf-production-phDeployR1` identity's exchange
works through the Tailscale Terraform provider. It does not test the credential a destroy uses,
which is the separate `sf-production-phTeardownR1` entry, nor the helper's own HTTP call or the
field names it reads. The probe must use the `sf-production-phTeardownR1` entry. Skip parts 1 and 2 until a probe is released.

> **Report back (Q-F part 1):** the HTTP status and the top-level JSON field names of the
> response (never the token).

### Q-F part 2: may `tag:pc-deployer` delete `tag:pcpilot` devices

With the same token, the helper reads `GET /api/v2/device/<node-id>`, checks the device, then
deletes it with `DELETE /api/v2/device/<node-id>` and expects a 404 afterwards. Your policy's
`tagOwners` gives `tag:pc-deployer` ownership of `tag:pcpilot`. Confirm on a disposable device
tagged `tag:pcpilot` (never the live host) that the delete succeeds and the read then returns
404.

Status codes alone are not enough. Before any delete, `delete_recorded` in
`hosting/paperclip-hermes/tools/sfwf/tailscale.py` compares the read response with the node
record and stops with `device-unverified` (the device then stays for you to delete) unless all
three hold:

- `nodeId` equals the recorded node ID, which the kit takes from `Self.ID` of
  `tailscale status --json`;
- `name` equals the recorded DNS name, which is `Self.DNSName` **without its trailing dot**
  (for example `probe.<tailnet>.ts.net`);
- `tags` is a list that contains `tag:pcpilot`.

On the disposable device, take `Self.ID` and `Self.DNSName` from `tailscale status --json`, strip
the trailing dot from the name, and compare them with `nodeId`, `name` and `tags` in the 200 read
response. These are the Tailscale API's device fields; part 3 checks the host's `Self` fields,
not these.

> **Report back (Q-F part 2):** the status codes of the read, the delete and the read after, and
> for each of `nodeId`, `name` and `tags` whether it matched (`tags` may be pasted; never the
> token).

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

> **Report back (Q-F part 3):** both `jq` outputs and the first install's `tailnet node:` line.

Then a reviewed PR sets `teardown.DEVICE_DELETE = True`. Until then, and for a rebuilt VM
that has no node record, delete devices by hand as in [Teardown](teardown.md#delete-the-tailnet-device-by-hand).
