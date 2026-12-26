# Fixed host bootstrap agent

Cloud-init installs `sf-host-agent` at `/usr/local/sbin/sf-host-agent`. It prepares
storage and generates the host delivery identity, without fetching a release.
The agent never creates or replaces the delivery key. It needs Python 3 and the
image's Git, Bash and cloud-init, plus the pinned age and Tailscale packages and explicit disk tools in the template.
It fetches from one repository, which cloud-init writes to `/etc/software-factory-source` when the VM is
created: one line, `owner/name`, in a root-owned file that nobody else can write. See
[Source repository](#source-repository).

The template also creates the local account `admin`, because Tailscale SSH signs in to an
existing account and the tailnet policy allows the operator only that name. It has a
locked password, no SSH key and passwordless sudo, so the check-mode Tailscale SSH rule
is the way in. Its primary group is `admin`, which Ubuntu cloud images already contain;
without that setting `useradd` fails and cloud-init reports an error. `default` stays first in `users`: it is the Azure provisioning account
`sfadmin`. An existing VM keeps its recorded custom data, so it never gains `admin` this way.
This has not run on Azure yet. After the first join, confirm over Tailscale SSH that
`sudo passwd -S admin` reports `L` and that `~admin/.ssh/authorized_keys` does not exist.

## Machine contract

[contract.json](contract.json) records the agent file's SHA-256, argv shapes,
stdout formats, lock behavior, exit codes, runtime outcomes and runtime bounds. The SHA argument
uses exactly `^[0-9a-f]{40}$`; matching uses fullmatch, including at end of input.
The agent uses only Python's standard library and runs with isolated Python.
Root ownership and non-writable-by-others checks cover the agent, its directory,
interpreter, tools and tool directories. Resolved tools must have execute
permission. Distribution interpreter symlinks have their owner and resolved executable checked. Linux symlink mode bits have no
access-control meaning; tracked links must resolve within the checkout and their
targets and parent directories must pass ownership/mode checks.

| Command | Lock | Standard output |
| --- | --- | --- |
| `recipient` | Nonblocking exclusive | One native age recipient line |
| `fetch <sha> [--prepare-only]` | Nonblocking exclusive | JSON with `fetched`, `path`; `prepared: true` after preparation |
| `status` | None, read-only | One JSON object, at most 2048 bytes including newline |

| Exit | Meaning | Runtime outcome |
| --- | --- | --- |
| 0 | Success | success |
| 1 | Internal error, generic stderr only | agent-unavailable |
| 2 | Usage or invalid SHA | invalid-request |
| 3 | Missing or unsafe delivery key, or recipient conversion failure | agent-unavailable |
| 4 | Verification or activation failure (see durability diagnostic below) | verification-failed |
| 6 | Data disk is not mounted | recovery-required |
| 7 | Preparation failed or timed out | prepare-failed |
| 8 | Lock busy | retry-later |
| 10 | Not root, or unsafe executable, directory or source file | unsafe-host |

The agent never returns 127. The `runtime_outcome` map also defines 127 (absent
agent) and unknown exits as **agent-unavailable**. Consumers stop on
invalid-request, verification-failed and prepare-failed; they do not continue
to deliveries or activation. Recovery-required routes to approved restore or
operator recovery; unsafe-host stops and alerts. Retry-later permits a bounded
retry. A failed recipient conversion (exit 3) means agent-unavailable; no failed
invocation may pin a recipient.
Status `source` is the content of the source file, or null when the file is missing or unsafe.
A status `cloud_init` other than `done` means not ready. Compare
status `agent_sha256` with the contract before invoking the agent for deployment.
`cloud-init status --format json` is parsed even on exit 1 or 2: degraded, error
and disabled are errors; running and not started are running; invalid output or
a timeout is unknown. See the [cloud-init CLI reference](https://cloudinit.readthedocs.io/en/latest/reference/cli.html#status).

Set managed Run Command `timeoutInSeconds` above the contract maximum: recipient
60 seconds, fetch 4200 seconds and status 60 seconds. Each local subprocess has
a 30-second timeout, network Git 120 seconds and preparation 3600 seconds.
The [managed Run Command reference](https://learn.microsoft.com/en-us/azure/virtual-machines/linux/run-command-managed)
describes root execution, instanceView exitCode, configurable timeouts and the
last 4 KB of output. P20 must probe root execution, absent-file exit 127 and
umask on the actual image. The agent sets umask 022 during checkout and restores
it; each state file is 0600. No subprocess diagnostic or key content enters the
status or journal. Status reports at most eight sorted checkout SHAs and a
`truncated` marker, a validated projection of `last.json`, the mount and key
safety, cloud-init readiness and the agent's descriptor-read file digest.
Status reports `tools` as an executable-name map with `ok` or `missing` values.
Missing package tools do not prevent polling during boot or after failed package
installation: status exits 0, and missing cloud-init yields `unknown`. An existing
unsafe tool still causes exit 10. Recipient requires age-keygen; fetch requires
Git and adds Bash and blkid for preparation. All commands check the agent and interpreter.

Preparation requires `/data` to be a mount whose `st_dev` matches the block
device `st_rdev` of the only device that `/usr/sbin/blkid` lists with the label `sf-data`; a foreign
mount, a missing label or [two labelled disks](#two-disks-labelled-sf-data) return exit 6 before Bash runs. The label probe is bounded to
ten seconds. Status's `data_mount` field reports only whether `/data` is mounted.
Preparation runs in a new session and discards stdout and stderr directly, so
exit 7 carries no cause: kit and third-party tools print output the agent cannot
filter. To diagnose a failed preparation, use managed Run Command to enter the
verified checkout of the failed SHA under the install directory:
`/opt/software-factory/kit-<failed-sha>/hosting/paperclip-hermes/kit`.
From that directory run `bash bootstrap.sh --non-interactive --prepare-only /data`.
Do not run from `current`, which may still point at the previous release.
Read the unfiltered output there; treat that output as sensitive.
On a first install, report first: after a Run Command by a person, `ph-teardown` no longer removes a host whose kit
was never prepared, because Azure's Activity Log shows that command (`backup-receipt-required`).
After any Bash exit or timeout, the agent signals the process group with TERM,
then KILL, giving children at least two seconds to handle TERM even when Bash
has already exited, with at most five seconds of waiting after each signal.
Even if Bash cannot be reaped after KILL, timeout returns exit 7 without an
unbounded wait.
Surviving children receive both signals so they cannot retain the kit lock.
A process stuck in kernel I/O may remain until the kernel releases it.
See [Python subprocess](https://docs.python.org/3/library/subprocess.html).
If preparation and activation succeeded but journaling fails, fetch preserves
exit 0 and the success JSON and adds `journal_error: true`. The runtime must
surface that diagnostic and use status to reconcile `current`; it must not
repeat successful preparation just to repair the journal. `last` can be stale.
If journaling also fails after an original nonzero exit, that exit is preserved,
including 3, 6 and 7, so the documented recovery mapping still applies.
Temporary-directory cleanup failures also preserve preparation exits 3, 6 and 7,
with empty stdout and the original exit recorded in `last.json`.
`journal_error` is added only when fetch already has a result object. An
unmounted `/data` (exit 6) and a verify-only journal failure (exit 4) print no JSON.
If replacement of `current` fails, fetch returns exit 4 without result JSON.
If replacement succeeds but its directory fsync fails,
fetch keeps exit 4 and prints `prepared: true` with `activation: "durability-uncertain"`; the journal
phase is `activation-uncertain`. The runtime must stop and reconcile `current`
through status before considering another preparation. This result confirms
replacement in the running system, without claiming crash durability. A journal
failure adds `journal_error: true` to this result as well. No exit code is added.
If temporary-directory cleanup fails after the activation directory sync has
completed, fetch returns exit 0 with the normal prepared result plus
`cleanup_error: true` and journals phase `prepared`. The completed sync is
tracked separately from replacement; cleanup failure cannot undo that outcome.

## Runtime ordering and receipt preservation

1. Confirm through ARM that no VM exists and record that observation.
2. Plan and apply with `bootstrap_custom_data = null` and
   `bootstrap_render_for_new_vm = true`. Empty protocol tags alone cannot prove
   absence: an existing VM awaiting first health approval also has no tags.
3. Record `invariants.custom_data` and `invariants.agent_sha256` in the receipt.
   `agent_sha256` is the digest of the agent embedded in that rendered custom
   data. It is null on every plan that reuses receipt bytes, because the
   current source agent may differ from the one the host runs; use the
   receipt's recorded digest for those hosts.
4. Poll `status` until ready and verify the agent hash. Run `recipient`, pin its
   output through the runtime's recipient protocol, then
   `fetch <sha> --prepare-only`, then deliveries and `sfctl`.
5. Every plan for an existing VM passes the exact receipt bytes and sets
   `bootstrap_render_for_new_vm = false`. Plan-guard remains authoritative for
   unchanged and known existing custom_data; these preconditions supplement it.

[Azure custom data](https://learn.microsoft.com/en-us/azure/virtual-machines/custom-data)
is base64 encoded, limited to 64 KB and cannot be updated on a single VM. The
module checks the encoded size conservatively. To change preparation for future
VMs, review the template, agent, contract hash and Terraform render fixture;
existing VMs keep the old receipt bytes byte for byte. Cloud-init installs only
this fixed agent. It does not fetch Git, select a release or join a tailnet.
After a rebuild onto a new OS disk, cloud-init creates a fresh identity and the
workflows pin it again. A preexisting key or symlink is never overwritten. The
creation block uses a private temporary, cleanup traps and an exclusive hard
link using `ln -T --` so a racing directory fails publication at the exact
destination. It syncs the completed identity before
linking and the containing directory after linking, before reporting success.
See [GNU ln](https://www.gnu.org/software/coreutils/manual/html_node/ln-invocation.html)
and [GNU sync](https://www.gnu.org/software/coreutils/manual/html_node/sync-invocation.html).
An existing empty key is reported as unsafe and requires operator recovery;
it is never automatically replaced.

## Storage and package pins

The template uses `/dev/disk/azure/scsi1/lun0`, the documented SCSI path for the
default `B*as_v2` sizes with SCSI controllers. The `vm_size` override is not
validated for controller type. An NVMe-controller override has no matching SCSI
path; a new unlabeled disk then leaves `/data` unmounted and causes preparation
exit 6. See [Azure disk mapping](https://learn.microsoft.com/en-us/azure/virtual-machines/linux/azure-to-guest-disk-mapping),
[azure-vm-utils](https://learn.microsoft.com/en-us/azure/virtual-machines/linux/azure-virtual-machine-utilities)
and [Ubuntu's image notes](https://ubuntu.com/blog/ubuntu-azure-vm-utils-included).
P19 must confirm the exact link on Ubuntu 24.04 for the chosen `vm_size`,
including a SCSI default and an NVMe override, and test retained-disk rebuilds.
The root-only cloud-init per-boot initializer scans the whole device, with the
first and last MiB checked first, then every interior byte. The data disk is a
fixed 64 GiB; this full read costs one slow first boot. The scan deadline defaults
to 45 minutes (`SCAN_SECONDS` in the installed script). Expiry refuses with
`scan-timeout` before any disk write, including when a read returns after the
deadline. Only a whole LUN-0 disk with no partition table, signatures or
partitions and all zero bytes can be formatted. Cheap `blkid -p`, read-only
`wipefs -n` and `lsblk` probes run before reading, refusing retained disks at once.
Probe errors also refuse initialization.

The initializer keeps the scanned block descriptor open and holds an exclusive
whole-disk flock during the scan and each write. It releases the lock before
`udevadm settle --timeout=20` so udev can process disk and partition events;
it reacquires the lock and rechecks device identity (`st_rdev`) before mkfs.
The held descriptor supplies the block type, whole-disk identity through
`/sys/dev/block/<major>:<minor>` (no `partition` file), and size through
`lseek(SEEK_END)`. The scan therefore covers the held device's full size.
Probes and write tools use real 0600 block nodes created with `os.mknod` from
the held descriptors' `st_rdev`, each in a fresh root-only 0700 temporary
directory under the validated state directory. These nodes are
removed on exit; leftovers from an interrupted boot are removed on the next boot
only when they are root-owned 0700 directories containing just a `block` block
device node. Symlinks and other lookalikes are left untouched.
The LUN-0 link and relevant nodes are checked immediately before and after each
write. The partition's descriptor-derived sysfs parent must match the scanned
device. An identity mismatch refuses with `device-changed` (a durable
`partial-init` already recorded before writing remains authoritative).
This binds pathname reopens to the verified device number; it assumes no
privileged tampering or kernel device-number reuse during hot removal.
GNU parted 3.6 canonicalizes its argument in `ped_device_get` and opens the
resulting pathname, so an inherited `/proc/self/fd/` path is insufficient.
E2fsprogs 1.47.0 passes the supplied name through to its Unix I/O manager's
open call; private nodes give both tools the same stable naming mechanism.
See [Noble parted source](https://packages.ubuntu.com/noble/parted),
[e2fsprogs Unix I/O source](https://github.com/tytso/e2fsprogs/blob/v1.47.0/lib/ext2fs/unix_io.c),
[systemd block device locking](https://systemd.io/BLOCK_DEVICE_LOCKING/),
[Linux open](https://man7.org/linux/man-pages/man2/open.2.html) and
[flock](https://man7.org/linux/man-pages/man2/flock.2.html).
P19 must verify a real first-boot format on the Ubuntu 24.04 Azure image,
including udev progress and label mounting. On a disposable blank disk, run the
installed initializer through `strace -f -yy -e trace=openat -s 256 -o /root/p19-data-openat.log /var/lib/cloud/scripts/per-boot/10-sf-data`.
Record the installed `parted --version` and `mkfs.ext4 -V` output alongside the
trace. Inspect the parted and mkfs process entries and confirm their writable
opens use the private `.../.device-*/block` paths, with device numbers matching
the LUN-0 disk and its partition in `lsblk -o NAME,MAJ:MIN`. The `-yy` fd
decoding prints block major:minor numbers; compare those numbers explicitly.
Include those opened paths and numbers in the P19 evidence;
fail the probe if either writer instead opens a reusable `/dev/sdX` pathname.

It creates one GPT partition and ext4 labeled `sf-data`. Before attempting GPT,
it durably records `partial-init`; a later partition-discovery or mkfs failure
keeps that reason across reboots, even when later probes refuse a signature or
partition. Only `formatted` or `mounted-existing` replaces `partial-init`; an
operator may remove the status file after reconciling the disk. Inspect and
reconcile the disk explicitly; signatures are never cleared automatically.
To recover from `partial-init`: (1) confirm with `lsblk -f` and `blkid -p`
that the disk is the intended LUN 0 data disk and holds no data to keep;
(2) either finish by hand (`mkfs.ext4 -L sf-data` on its single partition) or
reset it with a replacement blank disk or verified full-device zeroing. To
zero it, first `umount /data` if it is mounted from this disk, resolve the
target with `dev=$(readlink -f /dev/disk/azure/scsi1/lun0)`, zero only that
path (`blkdiscard -z "$dev"` or `dd if=/dev/zero of="$dev" bs=1M oflag=direct
status=progress`), then do a read-back check that the whole device is all zero:
`cmp -n "$(blockdev --getsize64 "$dev")" "$dev" /dev/zero` must report no
difference.
`wipefs -a` clears signatures only; GPT entries and mkfs metadata can remain
nonzero and the full scan will refuse them. (3) Remove
`/var/lib/sf-host-agent/data-disk.json` and reboot, so the initializer runs
again and mounts the label or formats the now-blank disk. On every boot, an existing `sf-data` label is
mounted without formatting. Both success outcomes require `os.path.ismount('/data')`
after `mount -a` and the mount's `st_dev` must match the block device `st_rdev`
resolved by `blkid -L sf-data`. A foreign or unmounted result refuses with `mount-failed` before a write
and preserves `partial-init` after a write. This label search is intentionally global and can
mount a retained filesystem outside LUN 0. All other disks are left untouched.
The root-only `/var/lib/sf-host-agent/data-disk.json` (0600 in a 0700 directory)
records `outcome` (`formatted`, `mounted-existing`, `refused`) and a bounded
`reason`: `blank`, `label`, `signature`, `partition`, `nonzero`, `not-whole-disk`,
`missing-device`, `scan-timeout`, `partial-init`, `device-changed`, `probe-error`
or `too-small`, plus `mount-failed` and `duplicate-label`. Status requires a root-owned regular 0600
status file, checked on the same open descriptor used to read it, and exposes the validated record as `data_disk`, or null
when missing or unsafe. A `partial-init` record is kept across later boots, but
only while it is a trusted root-owned 0600 file; any other previous status is
replaced. Before reusing a trusted `partial-init` marker, the initializer fsyncs
the state directory again; failure refuses before any write.
A dedicated exclusive flock on `STATE/data-disk.lock` covers the whole initializer
invocation, including leftover cleanup and recording. The root-owned regular
0600 lock file is opened with `O_NOFOLLOW`; it is separate from the disk lock.
A second invocation waits up to ten seconds, then logs `probe-error` and exits
without touching status, private nodes or disks. Unsafe lock files are also refused.
Exclusive disk locks retry for up to ten seconds, because udevd can hold its
shared lock briefly after settle; a lock still held then refuses as `probe-error`
before any write, or as `partial-init` after one.
Refusals also log one inspection line and keep per-boot
exit success; operators use `data_disk` to diagnose exit 6 from preparation.
See [cloud-init per-boot scripts](https://cloudinit.readthedocs.io/en/latest/reference/modules.html#scripts-per-boot),
[blkid](https://man7.org/linux/man-pages/man8/blkid.8.html),
[wipefs](https://man7.org/linux/man-pages/man8/wipefs.8.html) and
[lsblk](https://man7.org/linux/man-pages/man8/lsblk.8.html).
P19's retained-disk rebuild probe must include a disposable retained ext4 disk
with a damaged primary superblock and a recoverable backup superblock, including
a blkid-undetected filesystem. Verify that it is NOT formatted and its bytes
remain unchanged across rebuild and reboot; recover it explicitly afterward.
New disks get ext4 labeled `sf-data`, mounted by label at `/data` with `nofail`.
A retained disk without this label leaves `/data` unmounted: preparation fails
closed with exit 6. The kit requires a dedicated mount and places Docker and
containerd there. See the [cloud-init module reference](https://cloudinit.readthedocs.io/en/latest/reference/modules.html)
for mounts, pinned packages, `gz+b64` write_files, apt sources and runcmd. The
template deliberately uses no `disk_setup` or `fs_setup`, and the tests assert
that both are absent. Do not reintroduce them: their `overwrite: false` does not
protect a retained disk whose filesystem blkid cannot detect, and
`partition: none` can format even with overwrite false.

### Two disks labelled sf-data

Attach only one disk with the label `sf-data`. Two of them, for example the data disk and a copy of it, are
not supported: Ubuntu and the initializer could each take a different one. The initializer then refuses with
`duplicate-label` before it mounts or writes anything, and preparation returns exit 6 (`recovery-required`
in the workflow). If the second disk appears only after that check, the result can be `mount-failed`, also
with exit 6. The `/data` entry in `/etc/fstab` is separate: Ubuntu may already have mounted one of the
disks there at boot, so do not trust the content of `/data` until this is solved.

To solve it:

1. On the host, as root, list the disks with the label, then their size, LUN and serial number:

   ```bash
   blkid -c /dev/null -t LABEL=sf-data -o device
   lsblk -o NAME,SIZE,HCTL,SERIAL,LABEL,MOUNTPOINT
   ```

   The last number of `HCTL` is the LUN. The Terraform data disk is LUN 0.
2. Find out which disk is the right one. Compare the LUN with the data disks of the VM in Azure. If the LUN
   does not decide it, mount each disk read-only (`mount -o ro,noload <device> <empty-directory>`) and compare
   the content.
3. Detach the other disk in Azure. If it must stay attached, change its label, and only after you confirmed
   that it is the copy: `e2label <device> sf-data-copy`.
4. Restart the host. `sf-host-agent status` must show `"outcome":"mounted-existing"` in `data_disk`.

See [blkid](https://man7.org/linux/man-pages/man8/blkid.8.html),
[lsblk](https://man7.org/linux/man-pages/man8/lsblk.8.html) and
[e2label](https://man7.org/linux/man-pages/man8/e2label.8.html).

### Package pins

The age pin is a minimum: `1.1.1-1ubuntu0.24.04.3` from noble-security (also in updates).
Cloud-init installs the newest age from Ubuntu's signed index, and makes no delivery key
if that version is older. The Ubuntu index keeps only the newest update of a package, so
an exact version would stop every new VM of a published release at the next age update.
See [package metadata](https://packages.ubuntu.com/noble/age) and the
[Ubuntu changelog](https://changelogs.ubuntu.com/changelogs/pool/universe/a/age/age_1.1.1-1ubuntu0.24.04.3/changelog).
The [Ubuntu CVE review](https://ubuntu.com/security/CVE-2024-56327) and
[USN-8372-1](https://ubuntu.com/security/notices/USN-8372-1) report a plugin-name
validation issue, fixed for noble in `1.1.1-1ubuntu0.24.04.3+esm1` via ESM Apps.
That is outside the required public pockets and is not silently substituted.
The minimum version retains that known issue. The root-only identity generated here
is native X25519; the agent invokes only `age-keygen -y` with descriptor-read
input and accepts only native recipient output. The wider kit age usage needs
its own security follow-up.

Raise the minimum when a reviewed Ubuntu update fixes something that matters here; existing VMs' creation data
remains fixed. Tailscale keeps its exact pin,
`1.104.7` from the stable noble index: that repository also keeps old versions. `parted` and `e2fsprogs` are also
requested explicitly for the disk initializer; image-compatible disk utilities
and normal package dependencies remain apt-managed.

The embedded Tailscale armor has this SHA-256 checksum:
`53c6f7dfbd774839d9f37e6c5022ba952108aba9a0e556a56f292a9eb605d7cf`.
Its fingerprint is `2596 A99E AAB3 3821 893C 0A79 458C A832 957F 5868`.
The [stable package channel](https://pkgs.tailscale.com/stable/) publishes the
[noble source](https://pkgs.tailscale.com/stable/ubuntu/noble.tailscale-keyring.list)
and [armored key](https://pkgs.tailscale.com/stable/ubuntu/noble.asc). The
[Linux installation KB](https://tailscale.com/kb/1031/install-linux) links that
channel; its [installer](https://tailscale.com/install.sh) selects the same noble
repository and [binary key](https://pkgs.tailscale.com/stable/ubuntu/noble.noarmor.gpg).
The dearmored embedded key equals that binary key. These channels share a
publisher endpoint; the KB does not publish an independent fingerprint.
Cloud-init scopes the embedded key with `signed-by=$KEY_FILE`; boot fetches no
signing key. The review-time test hashes the armor against the constant above.
The KB does not establish that apt installs always disable auto-update, and
[Tailscale update docs](https://tailscale.com/kb/1067/update) describe tailnet
settings enabling updates for new devices. No code of this repository updates
Tailscale after that: the operator does it
[once a month](../../../../../../docs/operator/first-deploy.md#update-docker-and-tailscale-once-a-month).
Cloud-init never runs `tailscale up`.

## Release provenance and follow-ups

All Git invocations clear inherited environment/configuration, disable other
protocols, hooks, fsmonitor and recursive submodules, and enable object checks.
See [Git configuration](https://git-scm.com/docs/git-config) for protocol.allow,
core.hooksPath, transfer.fsckObjects and HTTP low-speed controls, and the
[Git environment reference](https://git-scm.com/docs/git#Documentation/git.txt-GITCONFIGNOSYSTEM)
for configuration isolation. Fetch uses depth one, no tags and no recursive
submodules. Release admission first lists `refs/tags/v*`, accepting only exact
`vX.Y.Z` names and their commit IDs; annotated tags require the peeled line.
Duplicate ref names fail closed. See [git ls-remote](https://git-scm.com/docs/git-ls-remote)
and [git fetch](https://git-scm.com/docs/git-fetch). Fetching a base-repository
SHA alone is insufficient evidence of release approval (P21). Existing checkouts
are never re-fetched and must retain their recorded `.git/config` digest before
Git can inspect them, plus their original commit, clean tree and safe ownership.

P22: `refs/tags/v*` must be protected by a tag ruleset restricting creation to
release automation and blocking update and delete, or by immutable releases
with equally restricted release creation. See [GitHub rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets)
and [immutable releases](https://docs.github.com/en/code-security/supply-chain-security/understanding-your-software-supply-chain/immutable-releases).
Residual trust is GitHub HTTPS and the actors able to create or move these tags.
This change does not add or verify a ruleset. P21 requires every delivered SHA,
job_workflow_sha, sf-approved-sha and kit_commit to be a release tag commit.

A flawed agent is fixed in custom_data for the VM's lifetime. A later released
kit step may replace `/usr/local/sbin/sf-host-agent` atomically; require_agent
must compare status `agent_sha256` against an allowlist. Until that step exists,
a fix requires a rebuild. A later **kit PR** owns that replacement step, alignment
of kit-control.py checkout with this tag check and Git hardening, and Tailscale
update policy. A later dependency-maintenance PR owns a Renovate regex manager
with the deb datasource for these `.tftpl` pins; renovate is outside this change.

### Source repository

The setting is `source_repo` in the instance's `bootstrap.json`, which bootstrap writes into the caller
workflows. The workflows take the repository from their own verified job context and pass it to Terraform as
`source_repository`, after the host settings, so no host or instance file can change it. Cloud-init writes it to
`/etc/software-factory-source`, never into the agent, because `contract.json` pins the agent's digest.

- `sf-host-agent` refuses to fetch (exit 10) when the file is missing, malformed or unsafe.
- `kit-control.py` makes the same checks before `sfctl upgrade` fetches a kit. Without the file it uses
  `agenticcodingops/software-factory`, so a kit that was installed by hand keeps working.
- Before each fetch and each upgrade, the workflows compare `source` in the agent's status with their own
  repository, and refuse with `source-mismatch`.

The custom data in the install receipt holds the same line, so the receipt records the source too. The file is
written once per VM: to change the repository of a host, rebuild the host. The host fetches over HTTPS without
credentials, so the repository must be public.
