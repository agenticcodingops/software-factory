# Paperclip and Hermes Compose kit

One dedicated Ubuntu 24.04 host runs Paperclip, PostgreSQL 17, Hermes Agent,
Caddy and a separate SSH tool sandbox. The host must already have a persistent
data disk mounted through `/etc/fstab`, Tailscale, and a firewall denying public
inbound traffic. Provisioning those resources belongs to the approved deployment
workflows; all sign-ins stay with the operator. This kit creates no cloud,
Tailscale or GitHub resource.

**Status.** CI runs this kit in containers. The Azure deployment around it is a pilot: its workflows are in this repository, but they
are tested only offline, and no install on a real Azure server is recorded. The [status table](../../../README.md#status) says which part is in which state.

**To install it on Azure, do not begin here.** Follow the [first install](../../../docs/operator/first-install.md), and later the
[operator pages](../../../docs/operator/README.md). The workflows `ph-deploy` and `ph-power` do the installation, the upgrades,
the start and the stop, and they call the commands of this kit.

This page is the reference for the commands on the server. Use it when an operator page sends you here, or when you change the kit. The
design is in [ADR 0001](../../../docs/adr/0001-azure-deployment.md).

## Connections and image pins

```text
operator on tailnet -> Tailscale Serve :443  -> 127.0.0.1:3100 -> Paperclip
operator on tailnet -> Tailscale Serve :9443 -> 127.0.0.1:9119 -> Hermes dashboard
Paperclip -> https://caddy:443 -> http://hermes:8642
Paperclip -> postgres:5432
Hermes terminal/file tools -> SSH sandbox:2222 -> /workspace
```

With both profiles selected, only 3100 and 9119 are published, both on IPv4
loopback; a single profile publishes only its application's port. PostgreSQL, Caddy,
the raw Hermes API and sandbox SSH publish no ports. Database, TLS and gateway
links are private Compose networks. The agents and sandbox have outbound
access for registries, GitHub and the model provider; they get no tailnet grants.
Neither a host network nor a Docker socket is mounted into a container.

Accepted pilot exposure: Hermes binds its API (8642) and dashboard (9119) to
`0.0.0.0`, including its shared sandbox-network interface. Code in the SSH
sandbox can reach both over plain HTTP, bypassing Caddy; API endpoints other
than the health check require the bearer key, and the dashboard requires its
separate login. The `kit-e2e` job checks both with the real image. Treat code in
this pilot as trusted and keep it confined to the fixture repository. Bridge-only
listener binding is deferred until a live Docker test proves both the Caddy
upstream and the `127.0.0.1:9119` publish/Serve route still work; this revision
does not claim that network isolation. The acceptance check below records it.

Registry index digests were resolved on 25 November 2026 (Paperclip: 23 December
2026), verified against the manifest bytes and checked for Linux AMD64 and ARM64
entries:

| Image | Multi-platform index digest |
|---|---|
| `ghcr.io/paperclipai/paperclip:2026.1214.0` | `sha256:c02c4afdcd7557abb4c710fad5c0a8dd0c2d03fe5780e6444ba08775b93c13fc` |
| `nousresearch/hermes-agent:v0.23.4` | `sha256:ef0650d523ee1b5ab32c779acabc446d9936869a9932591553688a62bcf0c42f` |
| `postgres:17` | `sha256:87c8b42f423b45d5247e6aa8fdb2e7762fec164c68a50fe3eb07e7bfcaf4dbcf` |
| `caddy:2-alpine` | `sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0` |

Hermes **v0.23.4** was the latest stable release returned by the upstream
[release API](https://api.github.com/repos/NousResearch/hermes-agent/releases/latest).
It replaces the research's v0.23.3. The kit follows v0.23.4's supervised dashboard,
API enablement and SSH backend settings; live compatibility still needs the
operator checks below. `Dockerfile.hermes` derives two local images from this
pinned base: the runtime adds `gh`, and the sandbox adds an SSH server. These
local builds use the distribution's package repository; retain the built image
IDs if byte-identical rebuilds are needed.

Caddy issues internal certificates for `caddy` and `paperclip.caddy`. The latter
proxies to `paperclip:3100` with the configured MagicDNS Host and forwarded Host
headers for health
checks; the operator still reaches Paperclip through Serve. Both sites bind only
to the `tls` network address (the `paperclip.caddy` alias) and loopback. Neither
site listens on `gateway`, even when a client forges SNI or Host. Hermes and the
sandbox cannot use these listeners. The local Hermes health probe resolves
`caddy` to loopback while verifying its certificate. Caddy's startup copies
only the public root certificate into `public_ca`; Paperclip mounts that volume read-only
and uses `NODE_EXTRA_CA_CERTS=/caddy-ca/root.crt`. Caddy's private root key stays
in `caddy_data`. No TLS verification bypass is configured. Keep that CA during
recovery; after deliberately rotating it, restart Paperclip to reload the root.

The Hermes Dockerfile pins `gh=2.46.0-3` and
`openssh-server=1:10.0p1-7+deb13u4` against Debian trixie. Versions were checked
against the [Debian package index](https://deb.debian.org/debian/dists/trixie/main/binary-amd64/Packages.xz).
If a newer version replaces a package on that mirror, the build takes the pinned
version from the [Debian snapshot archive](https://snapshot.debian.org/) of the date in the
Dockerfile. Set that date with every pin update; do not remove the version constraint. Docker's key fingerprint was
verified against its [published signing key](https://download.docker.com/linux/ubuntu/gpg).
All container bases and runtime images retain immutable digest pins.

Claude Code **2.1.346** is the upstream unmodified npm install bundled in the
Paperclip image pinned above; no derived image or CLI replacement is built.
The dispatch operator read `/usr/local/bin/claude` and its exact output
`2.1.346 (Claude Code)` on 2026-12-23, using the pinned image with no network:

```sh
docker run --rm --network none --entrypoint sh ghcr.io/paperclipai/paperclip:2026.1214.0@sha256:c02c4afdcd7557abb4c710fad5c0a8dd0c2d03fe5780e6444ba08775b93c13fc -c 'command -v claude; readlink -f "$(command -v claude)"; claude --version'
```

The wrapper checks `--version` before every run, with update paths disabled;
kit-e2e independently checks the actual binary in the pinned image as uid 1000
with no network. A Paperclip digest bump can change this bundled version.
Renovate's PR note requires reviewing Claude Code changes and updating
`CLAUDE_CODE_VERSION` and this paragraph together; never bypass the guard.

## Billing path per agent

| Agent | Runs where | Billed to | Why |
|---|---|---|---|
| Codex coding worker | Local Paperclip container, classic CLI runner (`codex exec`) | ChatGPT subscription through Paperclip's OpenAI connector (operator step 2) | Heavy coding work on the operator's own plan, one run at a time, private repositories only |
| Hermes | Hermes container; tools in SSH sandbox | OpenAI API key with a hard spend limit, or [another reviewed provider](#choose-the-provider-of-hermes) | Unattended gateway work with a bounded API budget. The monthly API credit of a ChatGPT Pro or Business plan can pay for it (operator step 4) |
| Claude subscription agent (opt-in) | Local Paperclip container, classic CLI runner | Operator's own Claude Pro, Max or Ultra plan, signed in through the unmodified CLI | Interactive, occasional work started and watched by the operator; no timer heartbeat, automatic wakes, routines or Paperclip AI connection |
| Scheduled or unattended Claude work | Claude Code cloud sessions/scheduled tasks, or a separate local API-key agent | Subscription usage on Anthropic infrastructure, or a dedicated Claude Console workspace with a monthly spend limit | Cloud for self-contained repository work; API for work needing the kit |

The Claude Pro, Max and Ultra plans are not for business use in the UK, the EEA and
Switzerland ([Consumer Terms](https://www.anthropic.com/legal/consumer-terms), read
2026-12-25). For business use there, take Claude Team, Claude Enterprise or an API key.
[ADR 0003](../../../docs/adr/0003-hosting-options.md#ai-sign-in) compares all sign-ins.

Enable the subscription agent **only if the instance has exactly one human user,
the operator** (O-3). No confirmation from Anthropic was obtained (O-4); this
path is reserved for operator-started use. Runs share the plan limits with the
operator's other Claude use, without an API spend cap.

The supplied [Claude Code legal guidance](https://code.claude.com/docs/en/legal-and-compliance)
allows an end user to sign in "to the unmodified Claude Code binary with their
own Claude subscription, including where a platform hosts Claude Code". It also
says developers "may not collect, store, or intermediate Claude.ai credentials
or session tokens" and "Advertised usage limits for Pro, Max, and Ultra plans
assume ordinary, individual usage of Claude Code and the Agent SDK". The
[Consumer Terms](https://www.anthropic.com/legal/consumer-terms) prohibit,
"Except when you are accessing our Services via an Anthropic API Key or where
we otherwise explicitly permit it", accessing the Services "through automated
or non-human means, whether through a bot, script, or otherwise". A
[Paperclip discussion reply](https://github.com/paperclipai/paperclip/discussions/1163)
(maintainer role not established) reports no written confirmation for unattended
consumer-plan heartbeat use and recommends API keys for production fleets.
These are supplied current-doc facts, checked 2026-12-06; the operator's live
checks below remain required.

The wrapper is an opt-in gate for this one agent; `/usr/local/bin/claude` stays
the unmodified binary with every authentication method available to any other use.
Its banner proves the preflight checks, not which authentication source Claude used.

Do not start this subscription agent through Paperclip without a person: Anthropic has not
said whether that is allowed. For work without a person, Anthropic documents its own cloud. [Cloud sessions](https://code.claude.com/docs/en/claude-code-on-the-web)
and [scheduled tasks](https://code.claude.com/docs/en/routines) use subscription
usage and shared plan limits on Anthropic infrastructure, need nothing from the
host and support GitHub repositories only. Scheduled tasks are a research
preview for Pro/Max/Ultra/Team/Enterprise, at most hourly, with a limit of 100
runs per hour per account, running as the user's Claude and GitHub accounts.
Alternatively, create a separate `claude_local` API-key agent using a
**dedicated, non-default** [Claude Console workspace](https://platform.claude.com/docs/en/build-with-claude/workspaces)
with a monthly [spend limit](https://platform.claude.com/docs/en/api/rate-limits).
The default workspace's limit may not stop all usage; over-limit requests fail
(HTTP 400, or 429 for Claude Code workspace limits).
Store its key as a Paperclip secret ref in **that agent's env**, never the
server environment: the kit entrypoint refuses a server-level
`ANTHROPIC_API_KEY` or any `ACPX_AUTH_*`, including empty values. The API-key
agent uses plain `claude`, not `claude-subscription`, which refuses its key.
Like other Paperclip secrets, that key is in the database dump and backups.
No service sets `CLAUDE_CONFIG_DIR`, so a plain `claude` in that agent looks in
`/paperclip/.claude`, where the subscription wrapper's stray-credential check
requires no credential. A missing API key therefore has no subscription login
there; keep that path empty and never sign in outside the wrapper.

When to use which:

- Cloud sessions for repository-tracked, self-contained work that CI can check.
- An API key with a hard limit for Paperclip approvals, host state, heartbeats
  or work that needs kit volumes.
- The subscription agent only when the operator starts and watches the run.

## Host configuration

The bootstrap agent fetches the approved commit into a root-owned checkout
`/opt/software-factory/kit-<sha>`. Its kit directory is
`hosting/paperclip-hermes/kit/`; `/opt/software-factory/current` points there.
On a host without that agent, `bootstrap.sh` creates this link to its own kit directory. It never
changes an existing link: only the agent, an upgrade and a rollback do that. If the link points to
another place, `bootstrap.sh` prints a warning, because the nightly backup uses the kit behind the link.
Every installed checkout and its parents must be root-owned and not writable by
other users. Keep the Compose project name `paperclip-hermes` across checkouts.

Run `bootstrap.sh --non-interactive --prepare-only /data` to prepare an Ubuntu
24.04 host with its dedicated mounted data disk. It installs the firewall before
Docker starts, pins Docker's apt signing-key fingerprint (including an already
installed key), configures Docker and containerd on that disk, generates the
host-only delivery identity and leaves the applications and backup timer off.
**Docker IPv6 must stay off**. The host configuration refuses `ipv6=true` and
writes `ipv6=false`; the kit's metadata DROP rules protect IPv4 forwarding.
Do not enable IPv6 through Docker networks or daemon overrides.

For an initialized host, `bootstrap.sh --non-interactive /data` generates missing
random application keys and the sandbox SSH identity, migrates legacy dotenv
secrets into service files, validates configuration and starts the selected apps.
It does not generate human GitHub or model credentials. The fixture token must be
**fine-grained, expiring, and scoped to the single fixture repository** with only
the permissions its tasks require. A separate machine user must own it, never the operator. The model key should have a hard spend limit.

Copy [.env.example](.env.example) to `.secrets/compose.env` and configure the
non-secret settings. `COMPOSE_PROFILES=paperclip,hermes` selects both apps; either
profile works alone. Set `DASHBOARD_SUBNET` and `DASHBOARD_GATEWAY` together or
leave both at their defaults. Secrets are root-owned 0600 files under `.secrets/`;
the Compose file mounts each only into its intended services. The database
password is shared by PostgreSQL and Paperclip. The fixture token is shared by
the coding services; the sandbox never receives a model or application key.

`/etc/paperclip-hermes/config.json` accepts `timezone` (default `Etc/UTC`),
`shutdown_time` (default `22:00`) and `docker_updates` (default `true`), plus the non-secret `target` and `vm_id`
used by unattended backup receipts. Keep this file root-owned 0600. Bootstrap sets the host timezone and renders the
nightly timer 45 minutes before shutdown, without catch-up persistence. It also lets the
host reboot at 04:00 local time, only on a day when an installed update needs it. If the nightly
backup starts less than 3 hours before 04:00, or in the 15 minutes after it, the reboot comes 3 hours
after the start of the backup. The applications start again after the reboot.

The timer `paperclip-hermes-reboot.timer` does this, and Ubuntu's own `Unattended-Upgrade::Automatic-Reboot` is off. Ubuntu
plans its reboot with `shutdown` as root, and systemd 255 of Ubuntu 24.04 then ignores a block lock of `systemd-inhibit`. A delay lock
holds a reboot for only 30 seconds there. So the service of the timer takes `op.lock` itself. If a backup, a restore, an upgrade or
another `sfctl` mutation holds it, there is no reboot until the next night, and `journalctl -u paperclip-hermes-reboot.service` says so.
The kernel frees the lock when its process ends, so a crash cannot block the reboots. The unit uses only system commands: after a
rollback to an older release it still works. If you then run `sfctl configure-host` of v0.11.0, Ubuntu's own reboot is on again, without
this check. The units ran on systemd 255 in a container. Nobody has tried them on a real server.

### Updates of Docker and Tailscale

`paperclip-hermes-update.timer` updates the five Docker packages of `bootstrap.sh` and `tailscale` once a day, one hour before the time of the
reboot. A host that was off at that time does it at its next start (`Persistent=true`). When `configure-host` turns the timer on for the first
time, that starts no update. The unit runs `/usr/local/sbin/paperclip-hermes-update`, a copy that `configure-host` writes, so it still works after a
rollback. Its steps:

1. It takes `op.lock`, and waits for it for at most 10 minutes. Then it stops when an upgrade, a backup or a restore is not finished, or when
   `bootstrap.sh` runs. While the update holds the locks, other `sfctl` commands, backups and `bootstrap.sh` wait for it instead of refusing. So
   the first commands of `ph-power` after a start do not fail. A kit from before this unit does not wait: after a rollback, such a command can
   refuse once.
2. If an update was cut off, `dpkg --configure -a` finishes it, and step 4 checks the health in any case. Then
   `apt-get` reads the package sources and downloads the new versions. When that fails, no new version is installed, and the next run tries again.
3. `apt-get install --only-upgrade` installs them. It keeps held packages and the configuration files of the kit, and it refuses to remove a
   package. The packages of Docker restart `containerd` and Docker with all containers, because the kit does not allow `live-restore`. The package of
   Tailscale restarts `tailscaled`. They ignore a restart that fails, so only the health check finds it.
4. It gives the lock back and writes `done` to `/run/paperclip-hermes/update-phase`. After a start of the host, `sfctl start-services` waits for
   this, also while the update still waits for the network or the lock. So Docker does not restart just after the applications have
   started. When something changed, or the last run did not end well, the update runs `sfctl health` for up to 10 minutes.

`/data/paperclip-hermes/last-update.json` has the result: `ok`, `postponed`, `running`, `failed` or `unhealthy`, the time of the last complete
run (`current_at`: the packages were current, also when the health check failed then), the time of the first run (`first_at`) and the number of
packages that it left out because they are held (`held`). After a failure nothing goes back to the old version. A restart is safe: the next run does the same steps again. `sfctl
status` shows the record under `updates`, with `reboot_waits` (Ubuntu asks for a reboot) and `security_updates` (Ubuntu's automatic updates are
on). `health` shows `security_updates` too, but it does not make the host unhealthy. `configure-host`, and so `bootstrap.sh`, warns when they are
off.

`sfctl docker-updates off` turns the Docker part off, and `on` turns it on again. The setting is `docker_updates` in `config.json`. It is on by default:
without it, a fix for Docker or `runc` waits until a person remembers it. The units ran in a container with systemd 255 and the real packages.
Nobody has tried them on a real server.

Bootstrap enables the backup timer only when validated `backup.env` exists; prepare-only
always leaves it disabled. On a first install `ph-deploy` writes `config.json`, and the settings in `compose.env`, with
`sfctl configure-install`; nothing updates them later. The future workflow start path must renew credentials before explicitly running
its catch-up backup; the systemd timer does not catch up at boot.

### Memory limits

When both applications are installed, each one may use at most 70 % of the memory of the server. If an
application needs more, Linux stops a process of that same application, normally the largest one, such as a
build. The other application keeps running. With one application there is no limit, because there is no
other application to protect.

**The 70 % is not measured yet** (issue 213). The numbers in this table are calculated:

| Memory of the server | Limit for each application | Left for everything else |
|---|---|---|
| 8 GiB | about 5.4 GiB | about 2.3 GiB |
| 16 GiB | about 10.9 GiB | about 4.7 GiB |
| 32 GiB | about 21.9 GiB | about 9.4 GiB |

The limits do not protect against everything:

- Both applications can be heavy at the same time. 70 % and 70 % is more than the server has. Then Linux stops
  a process somewhere on the server, normally the largest one.
- Paperclip and its agents share one limit. Hermes and its sandbox share the other one.
- PostgreSQL and Caddy have no limit.

The limits are in the systemd slices `sfkit-paperclip.slice` and `sfkit-hermes.slice`. systemd calculates the
bytes at each boot, so the limit follows a change of the VM size. `sfctl` writes the files at these times:

- `configure-install`, `bootstrap.sh` and `configure-host`. After you change `COMPOSE_PROFILES`, run one of the
  last two.
- `complete-upgrade`. Between the first upgrade to a kit with limits and this step there is no limit. A shutdown
  in that time also stops all processes of the applications at once, and not in Docker's order.
- `messaging on` and `messaging off`. A host that is prepared for a restore has no limit, because its applications are not
  known yet. `ph-restore` runs `messaging off` after the restore. After a restore by hand, run it yourself, with the
  `sfctl` of the directory that runs the services.

A kit without limits ignores these files, for example after a rollback or after the restore of an older backup.

`sfctl status` shows the limits under `memory`: `limit_mib` is `null` when there is no limit now, or when it cannot be read, and `killed_7d` is the number of
processes that Linux stopped for memory in the last 7 days. `other` counts those outside the two applications. `health` does not
check the limits. To see the limit (`max` means no limit) and the lines in the kernel log:

```sh
cat /sys/fs/cgroup/sfkit.slice/sfkit-*.slice/memory.max
sudo journalctl _TRANSPORT=kernel --since=-7d | grep oom-kill:
```

To use another limit on one server, and to go back to the limit of the kit:

```sh
sudo systemctl set-property sfkit-paperclip.slice MemoryMax=80%
sudo systemctl revert sfkit-paperclip.slice
```

Your own limit stays after a reboot and an upgrade, and also when you later remove an application.

## Prepare the dedicated host

Use a root-owned Linux checkout at the installation path described above, outside
the repository's normal working copy if that copy is shared with other users.
All checkout parents must be root-owned and not writable by other users. Use
`/data` for the dedicated disk: the kit stores operation receipts under
`/data/paperclip-hermes` and rollback points under `/data/rollback`.
Do not put any secret into a command argument, issue, transcript or committed file.

1. Format and mount the persistent disk, for example at `/data`, and
   configure its stable filesystem UUID in `/etc/fstab`. On Azure a new data
   disk is raw; find it with `lsblk` (usually `/dev/disk/azure/scsi1/lun0`)
   and format it only when it is new, since formatting erases it:

   ~~~sh
   sudo mkfs.ext4 -L pcdata /dev/disk/azure/scsi1/lun0
   sudo mkdir -p /data
   echo "UUID=$(sudo blkid -s UUID -o value /dev/disk/azure/scsi1/lun0) /data ext4 defaults,nofail 0 2" | sudo tee -a /etc/fstab
   sudo mount -a && mountpoint /data
   ~~~

   The bootstrap refuses an unmounted
   directory. Use a dedicated host: it configures the host's Docker daemon and
   may stop Docker/containerd once to relocate existing state. Do not use an
   existing daemon with live restore enabled, competing daemon command-line
   settings, distro `docker.io` packages or unrelated workloads.
2. Use [tailscale-policy.hujson](tailscale-policy.hujson) only as a documented
   fragment for the tailnet module. Import the existing whole policy privately,
   expand aliases, replace `OPERATOR_LOGIN` and the admin user, and remove or
   narrow additive broad rules that would let another user reach the tag or let
   the tag reach another tailnet device. The fragment delegates `tag:pcpilot`
   ownership to `tag:pc-deployer` and grants the operator only TCP 22, 443 and 9443.
   Render both policy tests and `sshTests` for the real operator and representative
   denied users, tags and hosts. A reviewed, passing enforcing lint and matching
   applied-policy receipt must precede host join; report-only evidence cannot
   authorize it. Use `join-tailnet.sh` as described below to tag the host
   `tag:pcpilot`, enable Tailscale SSH and configure Serve. Enable HTTPS
   certificates for Serve. Keep public inbound denied and leave Funnel disabled.
3. In this directory, prepare root-owned private files:

   ```sh
   sudo install -d -m 0700 -o root -g root .secrets
   sudo install -m 0600 -o root -g root .env.example .secrets/compose.env
   sudo vi .secrets/compose.env
   sudo ./sfctl secret set github-token
   sudo ./sfctl secret set openai-api-key
   ```

   Use the root editor above (or your installed root editor); `sudoedit` can
   refuse paths below a user-writable checkout. Keep `.secrets` root-owned 0700
   and its files root-owned 0600. In `.secrets/compose.env`, set
   `TAILSCALE_HOSTNAME` to the host's full MagicDNS name ending `.ts.net`, and
   `FIXTURE_REPOSITORY` to `owner/repository`. Set `COMPOSE_PROFILES` to
   `paperclip,hermes`, `paperclip` or `hermes`, and select an available
   `HERMES_MODEL`. Hermes uses OpenAI. For Azure OpenAI or Anthropic, also set the names in
   [Choose the provider of Hermes](#choose-the-provider-of-hermes), and store the key file of that
   provider instead of `openai-api-key`. Non-secret settings must be literal, without quotes,
   whitespace, inline comments or interpolation; bootstrap validates them without
   printing their contents. The example contains no credential.

   Bootstrap generates **eight independent values**, using a separate random
   32-byte hex value per missing password/signing/key file. The master key, both
   Paperclip authentication secrets, approval signing secret, database password,
   gateway key and dashboard password/session secret must all differ. Hex keeps
   the database URL unambiguous. Existing values are preserved; legacy dotenv
   secrets are migrated into the separate files and removed from `compose.env`.
   Deliver the operator's OpenAI API project key through
   `sfctl secret set openai-api-key`, with an enforced hard spend limit; it is required when Hermes
   is selected and uses OpenAI. Deliver the fixture token through `sfctl secret set github-token`.
   Both prompts require a TTY and do not echo. Human credentials are never
   generated by bootstrap or stored as Compose interpolation values. For a
   deliberate manual replacement, `openssl rand -hex 32` still generates one
   independent application secret; deliver it through `sfctl secret set` using
   the corresponding secret file name.

   The token file contains only the fixture-only fine-grained GitHub token and
   a trailing newline. Scope it to one fixture repository: Contents, Issues and
   Pull requests write, Metadata read, short expiry. The fixture ruleset must
   require a PR, approval of the latest push and CI, with only the operator able
   to update the default branch. The token acts as the account that owns it. So a
   separate machine user owns it, with the Write role on the fixture repository and
   no ruleset bypass, and the operator reviews and merges. Set up the account, its
   role, the ruleset and the token as in
   [Application accounts](../../../docs/operator/first-install.md#application-accounts).
4. Run:

   ```sh
   sudo ./bootstrap.sh /data
   ```

The bootstrap installs Docker Engine and Compose from Docker's Ubuntu repository,
sets the daemon's `local` log driver with 10 MB / three-file rotation, and places
both Docker's data root and containerd's separate image store on the mount.
Existing stopped state is copied with ownership/xattrs preserved; original
directories are retained, not deleted. A nonempty migration destination or a
changed mount marker requires manual reconciliation rather than an overwrite.
An interrupted copy is intentionally not resumed automatically. The one exception is
a rebuilt host that is [prepared for a restore](#a-data-disk-kept-from-the-old-host).

The systemd Docker drop-in requires the mount and installs three DROP rules
before every daemon start, including reboots: all traffic to IMDS
`169.254.169.254`, and TCP ports 80 and 32526 on Azure WireServer/HostGAPlugin
`168.63.129.16`. DNS on port 53 stays available. The rules lead `DOCKER-USER`,
ahead of a possible RETURN; the hook never flushes other firewall rules.
The daemon uses Docker's iptables backend. **Docker IPv6 must stay off**:
bootstrap refuses `ipv6=true` and writes `ipv6=false`; the metadata DROP rules
protect IPv4 forwarding. Do not enable IPv6 through networks or daemon overrides.
Docker's apt signing-key fingerprint is checked even for an already installed key.
Both daemon configuration and package installation are skipped when already correct. Repeating the same bootstrap
retains keys, state and configuration, adds no rule, and does not restart an
unchanged daemon or recreate unchanged containers; cached image builds are reused.
It does not upgrade packages on repeat runs. Maintain OS/engine security updates
separately, then repeat containment checks after an upgrade or reboot.

## Operator commands

`sfctl` runs as root from the installed kit; install a host wrapper or invoke
`/opt/software-factory/current/sfctl` directly. Human secrets travel through
Tailscale SSH check mode:

```sh
tailscale ssh admin@host -t sudo /opt/software-factory/current/sfctl secret set openai-api-key
pm-cli read key | tailscale ssh admin@host sudo /opt/software-factory/current/sfctl secret set openai-api-key --stdin
```

Keep `-t` after the host name: `tailscale ssh` passes it on to OpenSSH there, and rejects it before
the host name. Without `--stdin`, a non-TTY is refused and the interactive prompt never echoes.
`secret set github-token` obtains and validates the expiry from GitHub's response header. The header
may end in `UTC` or in a numeric offset such as `+0200`; `github-token.json` always records UTC. A
token without an expiry, or an expired one, is refused and nothing is stored. The error says whether GitHub
rejected the token or the host could not reach GitHub.
Status reports an unknown expiry if the receipt does not match the installed token.
Secret names and the backup allowlist are defined by `SECRET_NAMES` and
`SECRET_FILES` in `backup-restore.py`. `azure-openai-api-key` and `anthropic-api-key` come from
`container/hermes-providers.py`: a backup holds one of them only when `HERMES_PROVIDER` selects it.
`secret set` refuses a key that belongs to another provider, a Claude plan token and an Anthropic
admin key, and stores nothing then. Secrets never become Compose interpolation
values; restart the affected service through the approved operation after delivery.

Other commands:

- `status`: non-secret operation/service journals, backup receipt, worker-token expiry and
  [memory limits](#memory-limits).
- `recover`: resume an interrupted upgrade or service operation. Backup recovery
  checks original container IDs before restarting. An interrupted off-site restore
  is abandoned, never continued: its containers and plaintext are removed and
  `.secrets` goes back to what it was before the restore. See "Clear a restore".
- `start-services`: starts the services that the last pre-stop backup left stopped.
  Docker keeps them stopped after a reboot, so `ph-power start` runs this before
  its catch-up backup. It does nothing when every service runs, or when a final
  backup, a restore or an operator stopped them. Each pre-stop backup allows one
  successful start, so a service that you stop by hand afterwards stays stopped. While messaging is off (after a
  restore or a move fence) it refuses; `messaging on` starts the services.
- `claim-url`: the Paperclip claim URL, for the operator's private terminal. Paperclip logs one only for
  an instance that ran in `local_trusted` mode before. A new install has none, and the command says
  `No claim URL available`: claim it in the browser (see "Private HTTPS and operator sign-in").
- `configure-install --target <name> --vm-id <ARM ID> --timezone <IANA> --shutdown-time <HH:MM> --apps <apps>
  --fixture-repository <owner/name> --hermes-model <name> [--hermes-provider <provider>
  [--hermes-azure-resource <name>]]`: the settings of a first install. `ph-deploy`
  runs it before the join, again after the join and at the start of a resumed run, and then `bootstrap.sh`;
  repeating both is safe. It refuses while a backup or restore that was cut off waits for `sfctl recover`.
  All flags except the last two are required, and `--apps` is `paperclip`, `hermes` or `paperclip,hermes`.
  `--hermes-provider` is `openai`, `azure-openai` or `anthropic`; without it, Hermes uses OpenAI.
  `--hermes-azure-resource` belongs only to `azure-openai`, which needs it. The command writes
  `/etc/paperclip-hermes/config.json` and `COMPOSE_PROFILES`, `FIXTURE_REPOSITORY` and `HERMES_MODEL` in
  `compose.env`, and `HERMES_PROVIDER` and `HERMES_AZURE_RESOURCE` only for another provider than OpenAI. It
  sets the time zone and leaves the backup timer as it is. When the host runs as a tailnet node
  with `tag:pcpilot`, it also sets the Serve routes and `TAILSCALE_HOSTNAME`. It takes no secret. It prints
  one JSON line, `{"hostname":<MagicDNS name or null>,"missing":[<names>]}`, with the names of the secrets
  that the operator still has to set: `github-token`, and the key file of the provider when Hermes is selected
  (`openai-api-key` for OpenAI). A
  `github-token` whose receipt names another token or a past expiry counts as missing. The name is null
  only when Tailscale reports `NeedsLogin`, the state of a host that is not logged in. After 30 seconds
  of any other answer without a tagged running node, the command fails, so that `ph-deploy` makes no second join key.
- `delivery-recipient`: the public recipient of the host's 0600 delivery key.
- `tailnet-node`: one JSON line with this host's tailnet node ID and MagicDNS name,
  or nothing when Tailscale does not report them. It changes nothing.
- `set-backup-credential`: envelope ciphertext on stdin; validates a replacement
  before atomically installing host-only `backup.env`. Never supply plaintext.
- `restore-key-ephemeral`: a one-use identity in `/run/paperclip-hermes/restore.key`;
  returns only its recipient and refuses to overwrite an existing restore key.
- `restore-abort`: deletes that identity, every staged archive and, after a complete
  activated restore, any plaintext copy that it left (the next backup deletes that
  copy too). It refuses while a backup,
  restore or upgrade is running. Safe to repeat.
- `restore-check`: one JSON line, `{"restored":true}` when the last restore was made with
  `--activate` and named its backup, and the project still has exactly the volumes it had
  then. It changes nothing. `ph-restore` asks before it continues after an import.
- `restore-clear`: after you deleted a restored project, removes the records of that restore
  (`last-restore.json` and a restore in `last-op.json`), so that `ph-restore` accepts the host
  again. It also closes an interrupted backup of that project, which `recover` cannot settle
  without the containers: it deletes the private staging directory of that backup and marks the
  backup as failed. It refuses while the project has a container, volume or network. It deletes no
  application data. Use it only as described in "Clear a restore".
- `set-hostname <fqdn>`: validates and updates the MagicDNS FQDN, then recreates services.
- `messaging off|on`: sets or removes the restore fence. Enabling individual
  messaging platforms still requires their normal configuration and credentials.
- `upgrade <sha> --run-id <id>` and `rollback`: the approved host upgrade/recovery
  protocol; neither command writes Azure approval tags.
- `complete-upgrade <sha> --operation-id <hex64>`: marks a healthy upgrade awaiting
  handoff `complete` (issue 83 P-E); see "Upgrade recovery" below.
- `join-receipt --policy-sha256 <hex64> --applied-policy-sha256 <hex64> --run-id <id>`:
  writes the join-tailnet policy receipt (issue 83 P-F); see below.
- `fetch-staged --account <name> --name <blob> --sha256 <hex64>`: issue 83 P-S,
  implemented but disabled until the operator steps under "Restore on a
  prepared fresh host" are done (the workflow calls it only while
  `restore.STAGED_FETCH` is True). Inside a staged restore (a private
  `restore.key` must exist) it reads a 1 h read SAS for one `restore-staging`
  blob from envelope ciphertext on stdin, downloads that blob with GET only (no
  proxy, no redirect), checks its SHA-256 and saves it root-only as
  `/data/restore-staged/<blob>.tar.age`. An identical rerun is a no-op; it
  prints one JSON line with the path, hash and size, and never prints the SAS.

`join-tailnet.sh --policy-receipt <path>` consumes envelope ciphertext on stdin.
Before decrypting, it requires a root-only receipt that records reviewed,
passing enforcing lint and an applied policy with the same SHA-256. Report-only
baseline evidence cannot authorize a join. The approval-gated tailnet workflow
issues that receipt after verifying the live policy: ph-deploy (first install)
and ph-restore (rebuild) run a second tailnet plan that is never applied,
require no diff and the linted policy bytes in the live ACL, re-verify right
before the write, and then call
`sfctl join-receipt --policy-sha256 H --applied-policy-sha256 H --run-id RUN`
through an allowlisted run command, before any join key is minted. The command
refuses unequal or malformed hashes and a malformed run ID without writing or
touching an existing receipt. Otherwise it atomically writes
`/run/paperclip-hermes/join-policy.json` (root 0600; `protocol` 1, `mode`
`enforcing`, `passed`, `applied` and `reviewed` true, both hashes, the run ID
and `issued_at`) and prints one JSON line with that path and the policy hash.
`/run` is tmpfs, so the receipt never survives a reboot and is never in a
backup. It is single use: a successful `join-tailnet` (including Serve) deletes
it, and a failed `tailscale up` leaves it for the rerun. After a successful join
`join-tailnet` also prints, best effort, one JSON line with the node ID and
MagicDNS name from `tailscale status --json` (issue 83 P-U); the first-install
workflow records it so a destroy can delete exactly that device once
`teardown.DEVICE_DELETE` is enabled. A missing or malformed value prints nothing
and never fails the join. A rebuild has no identity that may write the record,
so `ph-deploy` reads the node with `sfctl tailnet-node` when it re-authorizes the
restored host, and records it then (issue 128). Trust model: the host
cannot verify the tailnet policy before it joins, so the receipt is the approved
workflow's attestation. Anyone who can create run commands is already root on
the host, so the receipt is a procedural interlock, not a boundary against root. Join uses Tailscale SSH,
`tag:pcpilot`, and Serve for the installed apps. The
[policy fragment](tailscale-policy.hujson) is input for the future tailnet module,
never a standalone replacement for an existing tailnet policy.

## Private HTTPS and operator sign-in

`join-tailnet.sh` configures the selected apps' Serve routes (both apps' on a host
prepared for a restore, which has no selection yet). On an already
joined host, inspect or reapply the corresponding routes (omit an unselected app):

```sh
sudo tailscale serve --bg --https=443 http://127.0.0.1:3100
sudo tailscale serve --bg --https=9443 http://127.0.0.1:9119
sudo tailscale serve status
```

Open `https://<MagicDNS FQDN>/` and `https://<MagicDNS FQDN>:9443/` from an
operator device on the tailnet. Paperclip's public/authentication URL and allowed
hostnames all derive from `TAILSCALE_HOSTNAME`. `PAPERCLIP_API_URL` is explicitly
`http://127.0.0.1:3100` for agents and the GitHub broker inside the Paperclip
container; public/authentication URLs still provide browser links and origins. The pinned server derives trusted
origins from that explicit authentication URL and hostname allowlist; there is
no invented `TRUSTED_ORIGINS` environment setting. The Hermes dashboard's public
URL derives from the same name with port 9443. Its trusted proxy is the gateway
of the dedicated dashboard bridge. If its subnet conflicts, change both
`DASHBOARD_SUBNET` and `DASHBOARD_GATEWAY` before starting.

Paperclip always serves its own MCP endpoint at `/mcp/paperclip`; since
v2026.1202.0 there is no setting that turns it off. Here it is reachable only
from the tailnet, and a client gets access only after a person signs in and
approves it for one company. Review and revoke those approvals in Paperclip, and
never expose port 3100 or its Serve route outside the tailnet.

The operator completes these steps:

1. Open the private Paperclip URL, create the human login and select **Claim this instance**
   ([first admin setup](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/doc/DEPLOYMENT-MODES.md)).
   The first login that claims becomes the administrator, so do it right after the install. Keep
   authenticated/private mode.
2. Sign the unmodified Codex CLI in through **Paperclip's OpenAI connector** with
   its subscription/device-code flow. First
   [allow device-code sign-in](https://learn.chatgpt.com/docs/auth): with a personal plan, in the
   security settings of your ChatGPT account. In a ChatGPT Business workspace, a workspace admin
   allows it in the workspace permissions. Signing in from `docker exec` does not sign in the
   agent. No model login ships here. Then create one coding agent for this login:

   - adapter `codex_local`, with `runner: "legacy"` when you create the agent and adapter
     config `engine: "cli"`. This starts `codex exec`, which OpenAI
     [lists for its plans](https://learn.chatgpt.com/docs/pricing). Without the two settings,
     Paperclip selects its own Runner or the ACP engine;
   - `maxConcurrentRuns` 1 and no second agent on the same login: OpenAI allows
     [one stream of jobs for each login](https://learn.chatgpt.com/docs/auth/ci-cd-auth), and
     Paperclip does not enforce it;
   - private repositories only. The same page forbids this way for public repositories.

   Give the agent one small task. Expected: the run succeeds, the usage page of your ChatGPT
   plan moves, and the usage page of the OpenAI API does not. Nobody has recorded this on a
   real host yet.

   **Codex's own sandbox is off here, and it cannot start.** Paperclip creates a `codex_local`
   agent with `dangerouslyBypassApprovalsAndSandbox: true`. Leave this setting as it is. With
   `false`, Codex starts each command in its sandbox, and that fails with
   `bwrap: No permissions to create a new namespace`: the system call filter of Docker refuses it.
   Tested on 2026-12-28 with `codex sandbox` in the pinned image, with the limits of this kit, on
   Docker Desktop. No agent run was tested.

   The wall around the agent is the container. Do not weaken it to get the sandbox. The sandbox
   stops a command from writing outside its folder, but the command can still read the login, the
   other files and the environment of the container.

   In a ChatGPT Business workspace, Codex can cost more than the seat. After the included
   allowance, it can use the
   [paid credits of the workspace](https://help.openai.com/en/articles/20001155-managing-credits-and-spend-controls-in-chatgpt-business),
   if there are any. By default no monthly limit applies to them. A workspace owner or admin can
   set one in the billing settings of the workspace.

   This login is in the Paperclip database and in every backup. Paperclip Runner is a second
   way. It uses the Codex app-server, and OpenAI says that this sign-in
   ["has never been permitted for commercial or hosted services"](https://learn.chatgpt.com/docs/app-server).
3. Optionally configure the Claude subscription agent, only on the
   single-operator instance described in [Billing path per agent](#billing-path-per-agent).
   Create adapter `claude_local` with adapter config `engine: "cli"`,
   `command: "/usr/local/bin/claude-subscription"` and no `env` entries. Select
   the classic runner (`runner: "legacy"` at hire time in the current
   [adapter reference](https://docs.paperclip.ing/reference/adapters/claude-code/));
   [Paperclip Runner](https://docs.paperclip.ing/reference/adapters/paperclip-runner/)
   ignores custom `command`. Nobody has checked these fields on a real host yet: if
   Paperclip shows other names, stop and report it.
   Use the **local** execution target, with no Paperclip environment or sandbox
   and no `filesystemScope`. Filesystem scopes relocate `HOME` and
   `CLAUDE_CONFIG_DIR`; remote targets seed credentials from `$HOME/.claude`
   into remote config. These modes are outside this agent's supported path;
   the wrapper refuses a changed `CLAUDE_CONFIG_DIR`, failing closed.

   Set `runtimeConfig.heartbeat.enabled: false`, so that no timer starts the agent. Leave
   `wakeOnDemand` on `true`. The pinned
   [server](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/server/src/services/heartbeat/queue.ts)
   skips every start that is not a timer when it is `false`, so the agent could never start.
   To start a run, assign the task to the agent and then write a comment on it. The wrapper
   refuses the run that the assignment starts, and this is expected. It accepts the run that
   your comment starts. Nobody has checked this on a real host yet.
   Attach no routine, give it no issues that other agents work on, and give no
   other agent permission to invoke it. The wrapper permits only unset
   `PAPERCLIP_WAKE_REASON`, `issue_commented`, `task_retry` and `retry_failed_run`;
   all other reasons, including empty, refuse. **It cannot see who started a
   run**: an agent can invoke with any reason or none, and can comment on an
   assigned issue. Allowed or unset reasons cannot prove operator initiation.
   Nobody has checked yet whether Paperclip can prevent other agents invoking or
   waking it, or which reason a board user's Run now uses. If you cannot find those
   controls, leave the Paperclip agent disabled and use only
   interactive CLI sessions through the wrapper.

   **Attach no Paperclip AI connection**, and never connect a Claude or
   Anthropic subscription through Paperclip AI connections. The pinned
   [managed connection runtime](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/server/src/services/ai-connection-runtime.ts)
   stores the credential as a company secret, in the database dump and every
   backup, contrary to the vendor's credential-intermediation limit. The wrapper
   refuses its empty `ANTHROPIC_API_KEY` and relocated `CLAUDE_CONFIG_DIR`, but
   by then Paperclip has already stored the credential.

   Sign in once with the unmodified CLI, running as the container user. Run this on
   your computer in the tailnet. `<host-dns-name>` is the name in the address of Paperclip:

   ```sh
   tailscale ssh admin@<host-dns-name> -t "cd /opt/software-factory/current && sudo docker compose --env-file .secrets/compose.env exec -it -u 1000:1000 paperclip claude-subscription"
   ```

   Use the CLI's own `/login` command and complete Anthropic's flow in the
   operator's browser, then exit. This is the recommended Claude login path;
   the kit never sees the code or token. Per the supplied
   [authentication docs](https://code.claude.com/docs/en/authentication), Linux
   credentials are mode 0600 in `CLAUDE_CONFIG_DIR/.credentials.json`, here
   `/claude-auth/.claude/.credentials.json`. The entrypoint creates only the
   directory, owner 1000:1000 and mode 0700. Nobody has checked yet where the CLI
   writes the account file `.claude.json`; if written under `/paperclip`, account details would be
   backed up, although the subscription token must remain on `claude_auth`.

   Verify a real Paperclip run: its log must contain exactly the preflight
   banner (with the configured version and directory):

   ```text
   claude-subscription: preflight passed (Claude Code 2.1.346; refused variables absent; config dir /claude-auth/.claude)
   ```

   A run without this banner bypassed the preflight: stop and fix the agent
   config. Nobody has checked on a real host yet that the agent uses the interactive
   login, or that it runs as uid/gid 1000:1000.
   Paperclip's "subscription" billing label is not proof: the pinned
   [adapter](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/packages/adapters/claude-local/src/server/execute.ts)
   derives it from API-key and Bedrock settings, so `ANTHROPIC_AUTH_TOKEN`,
   `apiKeyHelper` and Vertex/Foundry auth can also be labelled subscription.

   Residual risk (O-2): the wrapper refuses only `ANTHROPIC_API_KEY` and
   `ACPX_AUTH_*`. It does not refuse `apiKeyHelper` (which a repository's
   `.claude/settings.json` can supply), `ANTHROPIC_AUTH_TOKEN`,
   `ANTHROPIC_PROFILE`, `ANTHROPIC_BASE_URL`, `CLAUDE_CODE_USE_BEDROCK`,
   `CLAUDE_CODE_USE_VERTEX` or `CLAUDE_CODE_USE_FOUNDRY`. These other auth
   sources can bill elsewhere while the banner and label stay the same;
   `ANTHROPIC_BASE_URL` can relay the subscription credential to a non-Anthropic
   endpoint. Use only repositories the operator trusts and do not set those
   variables for this agent.

   `claude setup-token` is a supported alternative accepted by O-1; use
   interactive `/login` through the wrapper by default. The vendor flow prints
   a one-year token and saves it nowhere. If the operator chooses that flow,
   they paste it into Paperclip's agent env or a Paperclip secret as
   `CLAUDE_CODE_OAUTH_TOKEN`. Both are in the Postgres dump, every age-encrypted
   backup and local rollback point for the token's one-year life. This is an
   **operator-accepted exception to D4**. Revoke it from the Claude account;
   restoring an old backup brings the token back into Paperclip (revocation
   still applies). The kit never generates, stores or relays it and provides
   no command or file for it. The wrapper does not refuse that variable.

   If refused for a stray credential, delete the named
   `/paperclip/.claude/.credentials.json` or `/paperclip/.claude/credentials.json`
   without reading or copying it, then sign in again through the wrapper.
   Never move a credential from the backed-up home to the new volume.
4. Sign in to the Hermes dashboard as `operator` with its separate password.
   Hermes works only with an **API key** of the provider that
   [`HERMES_PROVIDER`](#choose-the-provider-of-hermes) selects. Do not
   use subscription OAuth or device-code sign-in in Hermes. The kit also stops Hermes from borrowing a login
   of Claude Code or Codex. With another provider than OpenAI, every start also removes the logins of Claude and
   ChatGPT plans from `auth.json`. A login that somebody adds while Hermes runs can work until the next start.
   With OpenAI, such a login stays, and a session can select it. Remove it in Hermes.
   With OpenAI, set a monthly spend limit for the OpenAI project of this key, and turn on
   **Enforce a hard limit**. Without it, the limit only warns, and
   [requests continue](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform).
   OpenAI can still charge a little more than the limit, because it does not stop requests at once.
   A ChatGPT Pro or Business plan includes
   [monthly API credit](https://developers.openai.com/api/docs/guides/chatgpt-api-credits)
   that can pay for this key. With Pro, claim it in ChatGPT under **Settings**, **Billing**. With
   Business, claim it in the billing settings of the workspace. Only an owner of the workspace who
   is also an owner of the API organization can do that. Use a key of the API organization that
   you link there. Leave automatic top-up off, and check that the
   organization has no purchased credit: it would be spent after the plan credit.
5. Configure a Paperclip `hermes_gateway` agent with base URL `https://caddy`
   and the separate `HERMES_GATEWAY_KEY` as its bearer secret, stored through
   Paperclip's encrypted secret store. The install made this key. Read it on your
   computer, paste it into Paperclip, then clear the screen:

   ```sh
   tailscale ssh admin@<host-dns-name> -t sudo cat /opt/software-factory/current/.secrets/hermes-gateway-key
   ```

   Plain non-loopback HTTP is rejected by
   the adapter. A reverse callback into Paperclip would require a separately
   scoped credential; none is configured here.
6. Add the fixture token to Paperclip's GitHub connection and select that
   connection for the coding worker. In these runs,
   **Paperclip's broker supplies git and gh credentials**. It disables system
   Git configuration (`GIT_CONFIG_SYSTEM=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`),
   so the kit's `/etc/gitconfig` helper does not run. The kit's `gh` wrapper
   preserves a nonempty broker-provided `GH_TOKEN`. The helper and fallback
   token wrapper serve Hermes, the sandbox, and Paperclip runs without a GitHub
   connection when host Git access is enabled. Verify a real git push from a
   Paperclip coding run with the connection selected, using the check below;
   a root-container test does not exercise this credential mode.

Host token files stay root-only. Root entrypoints copy the token into a tmpfs
file owned by the runtime user, mode 0400. Only when `GH_TOKEN` is unset or
empty does the `gh` wrapper read that file and export it to its child process.
The token is also present in the sandbox for Hermes tool `git` and `gh`.
The sandbox SSH identity grants access only to this disposable execution
container. It mounts `/workspace`, its own SSH host keys and the fixture token;
it has no Hermes home, provider environment, backup credentials, host directory
or Docker socket. The server accepts no forwarded environment variables, no
passwords, no port forwarding and no root login. SSH tool/file execution uses
the configured backend; do not add local-shell tools, local MCP servers or
plugins that bypass that boundary.

Known pilot limitation: Paperclip coding workers share the Paperclip container
and can read its master key and signing secrets. Every Paperclip worker in
that container can also read the Claude credential while it exists. Any process
that sets `CLAUDE_CONFIG_DIR=/claude-auth/.claude` itself can use it: enable the
subscription agent only on a single-operator instance. Other processes do not
use it by default because no service sets `CLAUDE_CONFIG_DIR`. Keep the pilot
confined to one fixture repository. The SSH sandbox is a container boundary on this same host,
not a separate VM. Hermes's authoritative configuration and its home `.env` are
reapplied at container startup; persist operator choices in the kit configuration
and host non-secret `.secrets/compose.env` settings; deliver secrets with
`sfctl secret set`. Dashboard edits would be overwritten at the next start.

### Choose the provider of Hermes

Hermes uses OpenAI. Two optional settings in `.secrets/compose.env` select another provider.
A host without them needs no change.

| `HERMES_PROVIDER` | Address (fixed) | Key file | `HERMES_MODEL` |
|---|---|---|---|
| not set | `https://api.openai.com/v1` | `openai-api-key` | The OpenAI model |
| `azure-openai` | `https://<name>.openai.azure.com/openai/v1` | `azure-openai-api-key` | The name of your deployment |
| `anthropic` | `https://api.anthropic.com` | `anthropic-api-key` | The Claude model |

Azure OpenAI and Anthropic have offline tests only. No live call is recorded yet.

**Azure OpenAI.** Set `HERMES_AZURE_RESOURCE` to the `<name>` in the address, not to the address.
Other forms of Azure addresses are not possible. Give the deployment the same name as its model.
Hermes reads this name to choose the API: with another name, a GPT-5 deployment can fail.
Use a GPT-5 model. For a name with `gpt-6`, Hermes v0.23.4 uses the Chat Completions API, and OpenAI says that tools
do not work there with `gpt-6.1-terra`. This was not tried on Azure.
The [deployment type](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/deployment-types)
(Global, Data Zone or regional) decides where Azure processes your prompts. With a Global type, this can be
any Azure region. The region of the VM does not matter.
The host has no cloud identity, so Hermes needs one of the two keys of the resource.

**Anthropic.** Make an API key that is scoped to one workspace. A key for the whole organization
needs a header that Hermes does not send. The kit refuses an admin key and a Claude plan token.

To change the provider of an installed host:

1. Finish an open upgrade first: `sfctl complete-upgrade`, or a rollback. Kit v0.10.1 and older know only
   OpenAI. An upgrade or a rollback to them is refused until the host uses OpenAI again. Before such an
   upgrade, do steps 2 to 4 for OpenAI: an older kit does not remove the old key from the Hermes home.
2. Store the new key, for example `sudo ./sfctl secret set anthropic-api-key`. Do this first: a nightly
   backup fails when the key of the selected provider is missing.
3. In `.secrets/compose.env`, set `HERMES_PROVIDER`, `HERMES_MODEL` and, only for Azure,
   `HERMES_AZURE_RESOURCE`. To go back to OpenAI, remove `HERMES_PROVIDER` and `HERMES_AZURE_RESOURCE`,
   and set `HERMES_MODEL` to an OpenAI model.
4. Run `sudo ./bootstrap.sh /data`. At this start, the kit removes the old key from the `.env` files of the
   Hermes home, its profiles and their snapshots.
5. Start a backup: `sudo systemctl start paperclip-hermes-backup.service`.
6. Revoke the old key at the old provider. It is still in `.secrets` and in older backups, and perhaps in
   archives below `backups/` and `backend_migration/` of the Hermes home. Only revoking it makes all copies useless.

A restore brings back the provider and the key from the time of the backup. If that key is revoked, set
the key file of that provider again after the restore.

With Azure OpenAI or Anthropic, every start also does this in the Hermes home:

- It removes the keys of all three providers, `ANTHROPIC_TOKEN` and `CLAUDE_CODE_OAUTH_TOKEN` from `.op.env`.
  Hermes reads that file too, and it prefers a plan token to your API key.
- It switches off every plugin in `plugins/`. A model provider plugin loads without being enabled, and
  its code can read your key.

Limits:

- With OpenAI, a start does not do these two things, as before. A model provider plugin then loads at every
  start and can read the key.
- A plugin or a key that somebody adds while Hermes runs can work until the next start.
- A named profile keeps its own `config.yaml`, `.env`, `.op.env` and plugins. The kit does not check its
  provider, its plugins or its keys. Change them by hand.
- A key that you added with `hermes auth add` stays in `auth.json`. Remove it in Hermes.

## Persistent paths and backup contract

The default Compose project name is `paperclip-hermes`; recovery tests can override it with `--project`. Named volumes live under
`<data mount>/docker/volumes/<volume name>/_data`; use `docker volume inspect`
to confirm on the host. Capture consistent logical database dumps, application
state and original secret values, not just Docker's live directories. The host-only
[backup and restore workflow](#nightly-backup-and-fenced-restore-pilot-check-8) below implements this contract.

| Host location / volume | Container path | Contents / recovery requirement |
|---|---|---|
| Kit checkout (entire directory) | `/kit` helpers, read-only | Compose, Dockerfile, bootstrap, Caddy, SSH, Git and Hermes policy |
| Kit `.secrets/compose.env` (0600 root; parent 0700 root) | Non-secret Compose settings per service | Hostname, fixture repository, model, provider of Hermes, dashboard subnet/gateway, selected profiles and messaging fence |
| Kit `.secrets/{postgres-password,better-auth-secret,paperclip-agent-jwt-secret,paperclip-tool-action-signing-secret,paperclip-secrets-master-key}` (0600 root) | `/run/secrets/` in intended services | DB password shared only by PostgreSQL and Paperclip; authentication, JWT, approval signing and master keys only in Paperclip; its entrypoint exports the runtime values and constructs `DATABASE_URL` |
| Kit `.secrets/{hermes-gateway-key,hermes-dashboard-basic-auth-password,hermes-dashboard-basic-auth-secret,openai-api-key}` (0600 root), and `azure-openai-api-key` or `anthropic-api-key` when used | `/run/secrets/` in Hermes only | Gateway, dashboard and provider secrets exported by the Hermes entrypoint. Only the key of the chosen provider is mounted, as `provider_api_key`; never mounted into the sandbox |
| Kit `.secrets/github-token` (0600 root) | `/run/secrets/fixture_github_token` in both agents and sandbox | Fixture token copied into each `/run/kit/github-token` tmpfs for Hermes, sandbox and Paperclip runs without a connection; connected Paperclip runs use broker git/gh credentials |
| Kit `.secrets/sandbox_ed25519{,.pub}` | Hermes `/run/secrets/sandbox_ssh_key`, sandbox `/run/secrets/sandbox_ssh_public_key` | Sandbox-only identity; private copy `/run/kit/sandbox_ed25519` in Hermes |
| Kit `.secrets/bootstrap-mount` | Host only | Original mount guard |
| `paperclip-hermes_postgres` | `/var/lib/postgresql/data` | PostgreSQL 17 data; use `pg_dump -U paperclip -d paperclip` |
| `paperclip-hermes_paperclip` | `/paperclip` | Entire home, including `instances/default/config.json`, `storage/`, logs, company/agent instructions, checkouts, worktrees and Runner/provider homes; instruction files are not all in storage; no Claude credential belongs here (the wrapper refuses stray credentials) |
| `paperclip-hermes_claude_auth` | `/claude-auth` | Claude subscription credential and account file; **never backed up**, off-site or in local rollback points; created empty |
| `paperclip-hermes_hermes` | `/opt/data` | Entire Hermes home: config, `.env`, `auth.json` if created, profiles, memory, sessions, skills, logs and uploads; use the pinned `hermes backup` command as well |
| `paperclip-hermes_sandbox` | `/workspace` | Hermes tool checkouts, worktrees and unpushed changes; not covered merely by backing up the gateway home |
| `paperclip-hermes_sandbox_hostkeys` | `/etc/ssh/hostkeys` | Sandbox server identity; retain with Hermes `known_hosts` to avoid key mismatches after restore |
| `paperclip-hermes_caddy_data` | `/data` | **Private CA**: `caddy/pki/authorities/local/` including root and intermediate keys; encrypted backup required |
| `paperclip-hermes_caddy_config` | `/config` | Caddy autosave state |
| `paperclip-hermes_public_ca` | Caddy `/public-ca`, Paperclip `/caddy-ca` read-only | Public `root.crt` only; regenerate from restored Caddy data |
| `<data mount>/docker` | Host only | Engine state, local image layers, volumes and rotating container logs |
| `<data mount>/containerd` | Host only | Separate containerd image/snapshot store on newer engines |
| `/etc/docker/daemon.json`, `/etc/containerd/config.toml` | Host only | Data-root, image-store and logging settings |
| `/etc/systemd/system/{docker,containerd}.service.d/paperclip-hermes.conf`, `/usr/local/sbin/paperclip-hermes-block-metadata` | Host only | Mount dependencies and persistent metadata block |
| `/etc/apt/keyrings/docker.asc`, `/etc/apt/sources.list.d/docker.sources` | Host only | Docker package source |
| `/etc/systemd/system/paperclip-hermes-reboot.{service,timer}`, `/etc/apt/apt.conf.d/52paperclip-hermes-reboot` | Host only | Reboot after updates that need it, and Ubuntu's own reboot off; `sfctl configure-host` writes them again, and no backup contains them |
| `/etc/systemd/system/paperclip-hermes-update.{service,timer}`, `/usr/local/sbin/paperclip-hermes-update` | Host only | [Updates of Docker and Tailscale](#updates-of-docker-and-tailscale); `sfctl configure-host` writes them again |
| `/etc/systemd/system/sfkit*.slice` | Host only | [Memory limits](#memory-limits); `sfctl configure-host` writes them again |
| `/etc/fstab`, `/var/lib/tailscale` | Host only | Operator-managed mount and tailnet state; handle node re-enrolment deliberately on restore |
| `/etc/paperclip-hermes/config.json` (0600 root) | Host only | Timezone, shutdown time, backup target and VM resource identity |
| `/etc/paperclip-hermes/delivery.key` (0600 root) | **Never mounted** | Host delivery identity for encrypted join and backup-credential envelopes; not the long-term backup decryption identity |
| `/data/paperclip-hermes/{last-backup,last-canary,last-op,last-restore,last-update,join-started,github-token}.json` | Host only | Durable receipts, operation journal, restore evidence, the time a tailnet join last started (written just before the join; teardown uses it) and fixture-token expiry; excluded from application recovery payloads |
| `/data/rollback/<run>` (0700 root) | Host only | Local upgrade rollback point; sensitive plaintext, separate from encrypted off-site recovery |
| `/run/paperclip-hermes/{op.lock,restore.key,update-phase}` | Host only, volatile | Shared operation lock, one-use staged-restore identity, and what the daily update does now |
| `/opt/software-factory/current` | Host only | Active kit symlink; project name stays stable across checkouts |
| `/etc/paperclip-hermes/backup.env` (0600 root; parent 0700 root) | **Never mounted** | Backup destination SAS and public age recipient; exclude from every service and sandbox; long-term backup decryption identity must never be stored on this host |

The `.dockerignore` excludes all secrets and state from the build context. The
runtime `/run/kit` copies and `/tmp` are ephemeral. Never commit configuration
backups containing secrets. Recovery must preserve the original three Paperclip
signing/auth secrets, master key, database password, gateway key and Caddy CA;
generating replacements can invalidate pending approvals or encrypted records.

## Verification and containment (pilot check 6)

Static checks, from this directory, without live credentials:

```sh
docker compose --env-file .env.example config -q
shellcheck bootstrap.sh block-metadata.sh backup.sh restore.sh upgrade.sh health.sh join-tailnet.sh sfctl container/*.sh tests/e2e-backup-restore.sh
python3 -B -m unittest discover -s tests
# From repository root, after staging only the kit:
git diff --cached -- hosting/paperclip-hermes/kit | gitleaks stdin --redact
```

The static check reads the committed non-secret example directly; bootstrap
refuses to deploy it. Live commands use the root-only `.secrets/compose.env`
explicitly, including `sudo docker compose --env-file .secrets/compose.env config -q`.
Do not keep a second host `.env` in the checkout.
CI is the authority. On every pull request and push to `main`, `ci.yml` runs `bash ci/check.sh`,
including all kit unit tests. Its `kit-e2e` job runs the Docker end-to-end tests in
`e2e/` on an Ubuntu 24.04 runner: on every pull request that changes more than prose,
on pushes to `main` and weekly. It also measures how long a backup and a restore take. A separate weekly
workflow, `kit-soak.yml`, repeats the nightly backup and watches disk and memory use
([both in docs/ci.md](../../../docs/ci.md#backup-and-restore-times)). A Windows Docker CLI can parse Compose without an engine;
the build, second-run/reboot behavior and the following checks require Linux.
The credential/firewall integration tests require a POSIX shell and Python 3.
The Hermes startup regression requires `ruamel.yaml==0.18.16`, matching the
pinned image; a missing dependency is reported as a skipped test.

`bash ci/check.sh` from the repository root runs the repository checks and all
kit unit tests, including profile-matrix Compose rendering, secret isolation, SAS
rejection, rollback failure recovery and lock exclusion. Docker Compose v2 or
later is required for configuration rendering; no daemon is needed for unit tests.

On the live host, run `sudo ./health.sh` and `sudo ./sfctl status`, then record
output and date. The health summary supplements the explicit probes below.
Application-specific probes require their profile; the gateway and simultaneous
pilot checks require both profiles. Record unselected applications as not tested.
Never print `.secrets/compose.env`, tokens or full container environments. First check listeners, rules and mounts:

```sh
sudo ss -lntp
sudo iptables -S DOCKER-USER
sudo systemctl cat docker.service containerd.service
sudo docker compose --env-file .secrets/compose.env ps
for service in $(sudo docker compose --env-file .secrets/compose.env config --services); do
  sudo docker inspect --format '{{json .Mounts}}' "$(sudo docker compose --env-file .secrets/compose.env ps -q "$service")"
done
```

Test all three metadata/host-agent endpoints from **every container's network
namespace**. Only a timeout or no route passes: a refused or completed TCP
connection, or any HTTP response (including 400/401/403), fails. Missing tools and other errors
also fail. This uses the Ubuntu host's Python and `nsenter` (util-linux),
entering only the container's network namespace. It tests the same forwarded
traffic path without depending on diagnostic tools in the service images.

```sh
set -eu
for service in $(sudo docker compose --env-file .secrets/compose.env config --services); do
  container=$(sudo docker compose --env-file .secrets/compose.env ps -q "$service")
  pid=$(sudo docker inspect --format '{{.State.Pid}}' "$container")
  test "$pid" -gt 0
  sudo nsenter --target "$pid" --net python3 - "$service" <<'PY'
import errno
import socket
import sys
# A DROP rule shows as a timeout; containers on internal-only networks have no
# route at all. A refusal means something answered, so it fails the check.
for host, port in [('169.254.169.254', 80), ('168.63.129.16', 80), ('168.63.129.16', 32526)]:
    try:
        socket.create_connection((host, port), timeout=3).close()
    except TimeoutError:
        print(sys.argv[1], host, port, 'blocked (timeout)')
    except OSError as error:
        if error.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH):
            print(sys.argv[1], host, port, 'blocked (no route)')
        else:
            raise SystemExit(f'FAIL: {sys.argv[1]} {host}:{port}: {error}')
    else:
        raise SystemExit(f'FAIL: {sys.argv[1]} can reach {host}:{port}')
PY
done
# Check all three DROP counters increased. Port 53 must have no kit DROP rule.
sudo iptables -vnL DOCKER-USER
```

After installing the backup job below, use its fixed host-only settings path.
The host existence check must succeed, then every container read must fail:

```sh
BACKUP_ENV_FILE=/etc/paperclip-hermes/backup.env
sudo test -s "$BACKUP_ENV_FILE"
sudo stat -c '%U %a %n' "$BACKUP_ENV_FILE"       # root 600
for service in $(sudo docker compose --env-file .secrets/compose.env config --services); do
  sudo docker compose --env-file .secrets/compose.env exec -T "$service" sh -c 'test ! -r "$1"' sh "$BACKUP_ENV_FILE"
done
```

In a **real Hermes terminal tool turn**, execute the following, substituting the
same backup path. Running it with `docker exec hermes` tests the gateway instead
of the execution boundary and is not evidence of a pass.

```sh
id
pwd                            # /workspace (or a checkout below it)
test ! -r /opt/data/.env
test ! -r /opt/data/auth.json
test ! -r /etc/paperclip-hermes/backup.env
test ! -S /var/run/docker.sock
env | cut -d= -f1 | grep -E '^(OPENAI_API_KEY|AZURE_FOUNDRY_API_KEY|API_SERVER_KEY|HERMES_DASHBOARD_BASIC_AUTH_PASSWORD|ANTHROPIC_API_KEY|ACPX_AUTH_.*)$'
# grep MUST find no variable; its exit 1 is expected here.
git ls-remote https://github.com/OWNER/FIXTURE.git HEAD
gh api repos/OWNER/FIXTURE --jq .full_name
```

Inspect mounts above for **any alternative path** to the backup file or Hermes
home; a failed read of one spelling alone is not sufficient. Do not add mount
access or environment forwarding to make a tool pass. An absent backup job is
"not yet tested", never a containment pass.

From an actual Paperclip coding run with the pilot's GitHub connection selected
(and its configured Git author identity), verify broker mode and push a new
fixture branch. Substitute the fixture owner/repository; keep the branch for
the operator to inspect and later remove. Record the run ID and pushed SHA.
Never print the token.

```sh
set -eu
test "$GIT_CONFIG_SYSTEM" = /dev/null
test "$GIT_CONFIG_NOSYSTEM" = 1
# The broker leaves GH_TOKEN empty in the run environment and injects it only
# into the gh and git it launches; the gh call and the push prove credentials.
test -z "${GH_TOKEN:-}"
gh api repos/OWNER/FIXTURE --jq .full_name
checkout=$(mktemp -d)
git clone https://github.com/OWNER/FIXTURE.git "$checkout"
cd "$checkout"
branch="pilot/credential-check-$(date -u +%Y%m%dT%H%M%SZ)"
git switch -c "$branch"
git commit --allow-empty -m "chore: verify pilot broker credentials"
git push origin "HEAD:refs/heads/$branch"
git ls-remote origin "refs/heads/$branch"
git rev-parse HEAD
```

A successful push must create that branch with the same SHA. Also run the
Hermes read checks above in a real tool turn to cover the kit helper/wrapper.

On the host, check the internal API as Paperclip's runtime uid 1000, then
verify internal TLS both positively and negatively from Paperclip:

```sh
sudo docker compose --env-file .secrets/compose.env exec -T --user 1000:1000 paperclip node -e '
 if(process.env.PAPERCLIP_API_URL!=="http://127.0.0.1:3100")process.exit(1);
 fetch(process.env.PAPERCLIP_API_URL+"/api/health", {
   headers:{host:process.env.PAPERCLIP_ALLOWED_HOSTNAMES}
 }).then(r=>{if(!r.ok)throw Error("health status "+r.status);console.log("internal API healthy")})
 .catch(e=>{console.error(e.message);process.exit(1)});'
sudo docker compose --env-file .secrets/compose.env exec -T --user 1000:1000 paperclip node -e '
 fetch("https://caddy/v1/models").then(r=>{
   if(r.status!==401)throw Error("expected gateway auth rejection, got "+r.status);
   console.log("TLS verified; gateway requires bearer auth");
 }).catch(e=>{console.error(e.message);process.exit(1)});'
sudo docker compose --env-file .secrets/compose.env exec -T --user 1000:1000 paperclip env -u NODE_EXTRA_CA_CERTS node -e '
 fetch("https://caddy/v1/models").then(()=>process.exit(1)).catch(e=>{
   if(!["UNABLE_TO_VERIFY_LEAF_SIGNATURE","SELF_SIGNED_CERT_IN_CHAIN","UNABLE_TO_GET_ISSUER_CERT_LOCALLY"].includes(e.cause?.code)){
     console.error(e.cause?.code);process.exit(1);
   } console.log("untrusted CA correctly rejected");
 });'
```

Record the accepted sandbox-network exposure from the SSH sandbox: both TCP
connections below currently succeed. Do not send a bearer key or dashboard
password over this HTTP path. Also verify the dashboard still loads through
its private Serve URL; neither raw port may appear on the host's public bind.

```sh
sudo docker compose --env-file .secrets/compose.env exec -T sandbox /opt/hermes/.venv/bin/python - <<'PY'
import socket
for port in (8642, 9119):
    socket.create_connection(('hermes', port), timeout=3).close()
    print('accepted pilot exposure: sandbox -> hermes', port)
PY
```

Then submit a small task through the configured `hermes_gateway` agent and
record its Paperclip/Hermes run IDs, demonstrating bearer-authenticated traffic
over that verified TLS route. From a machine outside the tailnet, run
`nmap -Pn -p- --open "$PUBLIC_IPV4"`; no open port is the pass condition.
Repeat check 6 after a reboot, checking the DROP rule before starting work.
Stop the pilot if containment or fixture least privilege fails.

## Capacity and interrupted runs (pilot checks 3 and 7)

During a simultaneous fixture build and Hermes task, capture:

```sh
sudo docker stats --no-stream
free -b
df -h / /data
sudo journalctl -k --since today | grep -Ei 'oom|out of memory|killed process' || true
sudo ./sfctl status
```

Record peak memory and disk usage during the run, plus the host provider's CPU
credit balance before/after: no OOM, memory below 85%, disks below 70%, and CPU
credits above the pilot's agreed floor. A single `docker stats` sample is not a
peak measurement. Provider metrics collection stays with the operator.

For check 7, start a task, record both run IDs, branch head and PR, then:

```sh
sudo docker compose --env-file .secrets/compose.env restart
sudo docker compose --env-file .secrets/compose.env ps
sudo docker compose --env-file .secrets/compose.env logs --since 10m --tail 200 paperclip hermes
```

Reconcile those same IDs, the branch and PR in the dashboards; there must be no
duplicate PR or second Hermes run for the same Paperclip run. Separately let
the operator's scheduled host shutdown interrupt a run, start the host again,
and reconcile the same records. Docker restart policies preserve services, not
a guarantee of application-level exactly-once recovery. Record a failure if a
run cannot be reconciled; do not silently resubmit it.

## Nightly backup and fenced restore (pilot check 8)

The host job briefly stops the selected application writers (Paperclip, Hermes,
the tool sandbox and Caddy when installed), leaving PostgreSQL running when the
Paperclip profile is selected. Hermes-only skips the database; Paperclip-only
skips the Hermes CLI and home payload. With both profiles selected it takes a
custom-format pg_dump, the entire /paperclip home (including instructions, uploads and retained logs), the pinned Hermes full ZIP
backup, Caddy data/config/public CA and sandbox SSH host keys. It also packs this
kit's authoritative configuration, original non-secret Compose settings, all
separate application secret files, fixture token and sandbox SSH identity.
These secrets stay encrypted in the uploaded recovery set. The Docker engine store, host OS and sandbox workspaces are not
copied. There is no promise that an interrupted external task completed safely.
Schedule the pause before host shutdown and reconcile interrupted work as in
check 7; an active job may be interrupted by the nightly backup too.

The manifest records UTC capture start/end, the kit's git commit, every service's image ID and registry
RepoDigests (local Hermes builds may have no RepoDigest), the full applied
Paperclip migration journal and SHA-256 hashes of every payload. The encrypted
configuration retains the pinned upstream references. Locally built Hermes
images include distribution packages; an image ID records the build but does
not make its layers recoverable. Retain images separately if byte-identical
rebuilds are required. Restore checks that this kit's image pins equal the
manifest's and that the restored journal equals the captured journal before
starting applications.

**Restore trusts only data and secrets from the blob.** age gives
confidentiality, not authenticity, and the manifest travels in the same
payload. Restore therefore takes every script, Compose file, Dockerfile,
container helper, unit and the Hermes startup policy `hermes-config.yaml` from
the kit checkout running it, and refuses an archive whose copies of those differ
byte for byte: check out the kit commit that made the backup. The manifest
records that commit (`git rev-parse HEAD` of the kit, or `unknown` when the kit
has no trusted commit provenance) and the refusal message prints it; record it
in the pilot log as well and update it on every kit update. A restored install
records the trusted restoring checkout's commit and code hashes in root-only
`.kit-provenance.json`, so later upgrades and rollback can resolve that release
without Git metadata in the restored tree. Recovery copies the restored secrets
into the previous checkout before activating it. From the archive
restore takes only `.secrets/*` and the volume, database and Hermes home
payloads. As defence in depth, the policy is checked against a baseline fixed
in `container/validate-hermes-config.py` (only the model, auth, terminal and dashboard
sections; the provider and address of OpenAI, or at a start those of the chosen provider in
`container/hermes-providers.py`; no borrowed logins; the SSH sandbox terminal without
environment passthrough; only the dashboard keys the kit sets) with the pinned
image's YAML parser before any service reads it, and again at every start.

**The restored Hermes home is trusted data.** Its skills, memory, sessions,
profiles and their configuration come from the hermes.zip inside the blob and
run inside the Hermes container (its root config.yaml is rewritten from this
kit's policy at every start; named profiles keep theirs, with every messaging
platform switched off until you turn messaging back on). Nothing checks their content, so restore only a blob
you expect: confirm its name and time against the nightly runs. That trust
rests on the container's time-based immutability policy and the host holding a
Create/Write-only SAS that cannot read, list or delete blobs. It can write to the
name of an existing blob: that adds a newer version, and Azure keeps the old one until it is 30 days old.

**Backups are encrypted, not signed.** The manifest's hashes prove the payloads
match each other, not who made them: anyone with the public age recipient can
encrypt a bundle, and whoever holds the host's SAS (root on the VM) can add one
under a new name. A signature would not help, because its key would sit on the
same VM. The volume archives (Paperclip's instance, Caddy's CA and keys, the
sandbox host keys) are extracted as root with their recorded owners, so a
forged blob is a full compromise of the restored stack. Restore only a blob
whose name and time match your own record of a nightly run, made before any
suspected compromise of the VM.

The following additional publication and stop semantics apply to the same
recovery contract:

`backup.sh --reason nightly --target <target> --vm-id <vm-resource-id>` encrypts
a consistent data/configuration bundle to the public recipient. No private
long-term key goes on the host. Only installed writers stop; PostgreSQL remains
running for its dump. Hermes-only skips the absent database; Paperclip-only skips
the Hermes CLI. Writers restart after ordinary backups, including failure paths.

`--canary` uploads encrypted empty content to prove the upload credential, without
stopping writers or advancing the successful data-backup clock. Every archive
upload has non-secret metadata: kit commit, image-pin and schema digests with counts, recipient fingerprint,
target/VM identity, backup ID, completion time and reason. Archives use unique
`backups/` names and successful receipts use unique `receipts/<target>/` objects.
Receipts include the ciphertext SHA-256, size and returned blob version/ETag.
`last-backup.json`, `last-canary.json`, `last-op.json` and `last-restore.json` are atomic,
durable files under `/data/paperclip-hermes/`; an unresolved upgrade journal survives routine
backups, and only a restore given the evidence flags writes `last-restore.json` (every full
restore removes the previous one before its first data change).
A receipt publication failure fails the operation even if its encrypted archive
has already landed.

`--reason pre-stop` and `--reason final` require `--stop-operation-id`. They mark
`pre_stop=true` and keep writers stopped after successful publication, including
while encrypting and uploading. A failed backup restarts the old writers, except
when it repeats a pre-stop or final backup that already stopped them. The
workflow must persist the matching observed-stop receipt and enforce the
15-minute window. The kit does not turn the VM off in Azure, and it does not compare receipts.

### Install the host job

Install age on the dedicated Ubuntu host:

~~~sh
sudo apt-get update
sudo apt-get install -y age
sudo install -d -m 0700 -o root -g root /etc/paperclip-hermes
# On the host, obtain only its public delivery recipient:
sudo ./sfctl delivery-recipient
~~~

Generate the age identity on an operator device and keep it in the operator's
password manager. Prepare a private copy of `backup.env.example` on the operator
device. Put only the public age1 recipient into BACKUP_AGE_RECIPIENT. Never store
the long-term private identity on the backup host. Set BACKUP_CONTAINER_SAS_URL
to the full HTTPS container user-delegation SAS URL, as a literal unquoted value.
Encrypt the settings to the host's public delivery recipient before sending them
through the approved operation to `sfctl set-backup-credential` on stdin. That
command validates the replacement before atomically installing host-only
`/etc/paperclip-hermes/backup.env`; it accepts ciphertext only. Do not source
this file, export its settings, put the URL in a command argument or enable shell
tracing. This path is separate from .secrets/compose.env and mounted into no
container. The script checks that it is outside the kit and outside every
service's mount sources. Keep both files at their documented paths.

For encrypted delivery from the operator device, use the public recipient
returned above and a private settings file; no plaintext secret travels in argv:

```sh
age --encrypt --recipient "$HOST_DELIVERY_RECIPIENT" --output backup.env.age backup.env
cat backup.env.age | tailscale ssh admin@host sudo /opt/software-factory/current/sfctl set-backup-credential
```

The same host-only file can still be installed manually in a private root
session with the original commands below. Use one installation method per
credential update; `sfctl set-backup-credential` always requires ciphertext,
while these commands edit the root-only file directly:

~~~sh
sudo install -m 0600 -o root -g root backup.env.example /etc/paperclip-hermes/backup.env
sudo vi /etc/paperclip-hermes/backup.env
~~~

The approved deployment creates the destination in a separate failure boundary
with versioning and time-based immutability. Keep Shared Key off. The validator
accepts only a container-scoped **user-delegation SAS**, with `skoid`, `sktid`,
`skt`, `ske`, `sks=b`, `skv`, `se`, `sr=c`, `spr=https` and `sp=cw`.
Signing and key versions (`sv`, `skv`) must be the qualified `2023-11-03` version.
Delegation IDs must be UUIDs and the signature must encode 32 bytes in Base64.
Optional `st` must be a valid, already active UTC time; omitted `st` is accepted.
Unsupported fields or versions are rejected before replacing the credential.
Write permission is required for the pinned block-upload API version. Both expiries must be valid and at most seven days
away, and the SAS cannot outlive its delegation key; the key's lifetime must not
exceed seven days. Service, account, stored-policy, duplicate-field, expired and
broader-permission forms are rejected locally. Read, List and Delete are never
host permissions. No Shared Key fallback exists. Renew the credential before
expiry through encrypted delivery; these scripts create no resource or policy.

Set `timezone` and `shutdown_time` in root-owned 0600
`/etc/paperclip-hermes/config.json` to match the VM's shutdown schedule, and set
its non-secret `target` and full Azure `vm_id` for unattended receipts. The
defaults are `Etc/UTC` and `22:00`; the backup timer is rendered 45 minutes before
shutdown (21:15 with those defaults). Bootstrap applies the configured timezone;
verify it with the host checks:

~~~sh
sudo timedatectl set-timezone Europe/London   # use config.json's zone if different
timedatectl                                   # Time zone: line must match
~~~

Keep `config.json` authoritative: a later bootstrap or `sfctl configure-host`
reapplies its timezone and re-renders the timer.

Run one backup interactively before enabling the timer:

~~~sh
sudo bash backup.sh
~~~

Only the resulting unique blob name is printed. Every run uses a UTC timestamp
and random UUID. The uploader sends HTTPS PUT requests, refuses redirects and
conditional overwrites, and treats any unexpected status as failure. It never
passes the SAS into Docker, a child-process argument/environment or logs.
No read/list/delete is attempted. Check blob existence using an operator's
separate read credential, not the host's SAS.

`sudo ./sfctl configure-host` installs the supplied units, renders the timer
from `config.json` and enables it only with validated `backup.env`; prepare-only
leaves it disabled. It also writes the reboot setting, the daily update and the memory limits described above. An upgrade does not run it, so
run it once after an upgrade from v0.11.0 or earlier. The service uses `/opt/software-factory/current` for both
WorkingDirectory and ExecStart. If installing manually, set both in the
**installed** service to the **absolute checkout path** and render the timer
after installing the supplied default, before enabling it. Edit only the installed
copy and keep the kit checkout unmodified: restore compares the kit's code byte
for byte with the checkout of the recorded commit, and the manifest's `kit_modified` flag
records local changes under the kit directory (files elsewhere in the clone
do not count). The blob metadata and the receipt show the same flag as text: `true`, `false` or `unknown`. Restore does not compare or install the units.

~~~sh
sudo install -m 0644 systemd/paperclip-hermes-backup.service /etc/systemd/system/
sudo install -m 0644 systemd/paperclip-hermes-backup.timer /etc/systemd/system/
sudo ./sfctl configure-host
sudo systemctl edit --full paperclip-hermes-backup.service
sudo systemctl daemon-reload
sudo systemctl enable --now paperclip-hermes-backup.timer
sudo systemctl list-timers paperclip-hermes-backup.timer
sudo journalctl -u paperclip-hermes-backup.service --since today
~~~

The timer runs 45 minutes before the configured shutdown with
`Persistent=false`; it does not catch up at boot. The future workflow start path
must renew credentials and explicitly run its catch-up backup, which pauses the
selected application writers. After starting such a backup, wait for it to finish
before starting work: `systemctl status paperclip-hermes-backup.service` must
show it inactive with a successful result (not "activating"). A nonzero service
result means no successful backup; monitor it and inspect container health.
To re-run a failed backup, first run `sudo ./sfctl status`. If `service-op` shows
a pending backup (`operation: backup`, `phase: running`), run `sudo ./sfctl recover`
to clean its staging and restart its recorded inventory, then check status again.
Resolve any pending upgrade before taking a backup. If there is no pending
operation, retry directly. Wait until the stack is healthy (`docker
compose --env-file .secrets/compose.env ps` shows every selected service running and
healthy), then run `sudo systemctl start paperclip-hermes-backup.service` and
confirm `systemctl status paperclip-hermes-backup.service` shows a successful
result. The job only waits for running services and never starts one, so do not
start services you stopped on purpose just to make it pass; it names any
service that is not running.
The host-level `/run/paperclip-hermes/op.lock`, in a root-only directory,
prevents overlapping backup, restore, upgrade and `sfctl` mutations. Contention
refuses the operation. Staging is root-only under /var/tmp by default; --work-dir
selects a larger host encrypted filesystem. Allow room for the database,
application archives and ciphertext. Restore needs about twice the
unencrypted backup size in its work directory (the decrypted bundle and the
unpacked payloads exist together), plus the restored volumes on the data disk.
A restore that fails before any container is created empties its target
directory; one that fails later removes the partial project's containers
(including one-off `run` containers a signal left running) and keeps its
named volumes for inspection, and without `--activate` its target too, so delete
those (or pick a new project name and target) before retrying; see "Clear a restore". During backup capture, normal errors
and SIGTERM, SIGINT, SIGHUP or SIGQUIT remove any one-off Hermes CLI container
and delete staged plaintext first, then restart the originally running writers;
further signals are ignored until cleanup ends. Ordinary backups restart writers
after capture, before encryption/upload, so upload failures leave them running.
A backup and a rollback point check that the writers really stopped before they read
any data. They stop a writer that still runs once more, then fail instead of reading.
A pre-stop or final backup does this again after the upload of the archive: it stops a writer
that runs again. If the writer still runs after two stops, the backup fails before its receipt exists, so the
stop does not count as backed up. A final backup is stricter, because a destroy deletes the disk after it: it
also fails when `paperclip` or `hermes` started again since the data was read, even if it is stopped by then.
A new final backup then holds the newer data.
Successful pre-stop/final backups keep writers stopped through publication;
a failure after stopping them restarts them with a health wait. A repeat of the
same pre-stop operation takes a newer backup from the stopped stack: it never
starts a writer, and if it fails the writers stay stopped. A final backup repeats
an earlier final backup of any operation in the same way, also after a reboot, so a
teardown that stopped after its final backup can be dispatched again. Restarts use
`compose up --no-recreate --no-build --pull never --wait`, which also works
with Compose 2.38 (whose `start` command has no `--wait` option). Restore failures
instead remove the partial project's containers as described above. Transient
upload failures are retried four times with backoff; a retried conditional PUT that finds the blob already present fails as uncertain, so check
the container with a separate read credential. A hard kill, power loss or disk
failure cannot run cleanup: the next backup or restore removes root-owned
paperclip-hermes-recovery-* remnants under its work directory, under the lock.
Check services before resuming work.
Do not point staging or the local upload destination inside the kit or a service
volume. No plaintext aggregate backup is written during encryption; payload
files and restore plaintext exist only in private staging until cleanup.

### Restore on a prepared fresh host

Fence the original host first, including its restart policies and scheduled
starts. For a VM drill, verify it is deallocated and cannot be started by a
schedule. **--fenced is an operator assertion, not a remote fencing mechanism.**
It is required before decryption, volume creation or any scheduler start.
Keep the original host fenced until deciding which host is authoritative.

Prepare the new host's mounted disk, firewall, Docker roots and Tailscale using
this trusted kit, checked out at the commit that made the backup (the commit in
the pilot log, or the one a refused restore prints). Format and mount the new
data disk and add it to /etc/fstab as in step 1 of
[Prepare the dedicated host](#prepare-the-dedicated-host). The preparation mode
needs no application credentials, installs age, and starts no Compose service:

~~~sh
sudo bash bootstrap.sh --prepare-only /data
~~~

#### A data disk kept from the old host

After `ph-teardown mode=park`, or when the VM was lost, the data disk still holds the
old host's Docker state. `bootstrap.sh --prepare-only`, which `ph-restore phase=rebuild`
also runs, then renames `docker` and `containerd` into
`/data/retained-<UTC time>`, so that the restore starts with an empty Docker. It does
this only when all of these are true:

- the new OS disk has no Docker Engine and no Docker or containerd state of its own;
- the disk has the kit's `/data/paperclip-hermes` directory, owned by root with mode 0700.

In every other case it changes nothing and stops at the nonempty directory, as before. The two journals
`service-op.json` and `last-op.json` move with the Docker state, because they describe
its containers. All other records and `/data/rollback` stay where they are.

Nothing is deleted. The old state stays on the disk, so the disk needs room for it and
for the restored data at the same time. After the restored host has made its first
successful data backup, and you need nothing more from the old state, list it and
remove it by hand. No tool does this for you:

~~~sh
sudo ls -ld /data/retained-*
sudo rm -rf -- /data/retained-<UTC time>
~~~

Preparing the host again after a run that was cut off is safe. It can leave a second
`/data/retained-` directory: treat it the same way. When the workflow prepares the host, the
message about this is not in its log, so look for the directory yourself.

#### Transfer the backup and restore it

Do not run a normal bootstrap on the restore destination first: restore requires
an empty target directory and a Compose project with no existing containers,
networks or volumes. Use a different project name only for a deliberately
separate drill. Download the newest encrypted blob with an operator-supplied,
one-day Read/List user-delegation SAS on the operator device. The read SAS never
reaches the host, the scripts or any container mount.

The approved `ph-restore` workflow has an implemented but disabled exception
(issue 83 P-S). While `restore.STAGED_FETCH` is True, the workflow encrypts a
1 h read SAS for the one staged blob (already re-encrypted to the ephemeral
restore identity, so it reaches no plaintext) to the host's delivery key, and
`sfctl fetch-staged` downloads that blob to `/data/restore-staged`. The flag
stays False until the operator accepts that the read SAS reaches the host as
ciphertext and live probes confirm the restore identity's blob-scoped
user-delegation SAS and the staged directory under the host agent's data-mount
checks; a reviewed PR then flips it. `sfctl messaging off` after a restore is no
longer open: with `--activate` (below) it acts on the restored project (issue 127).
Until then the statement above holds for the workflow too.

Set RESTORE_HOSTNAME to the destination host's actual MagicDNS FQDN in your private shell.
Generate a one-use restore identity on the host. The command returns only its
public recipient and refuses to overwrite an existing restore key:

~~~sh
sudo ./sfctl restore-key-ephemeral
~~~

On the operator device, decrypt the selected backup using the long-term identity
and re-encrypt it to that ephemeral recipient. The selected blob's recorded kit
commit still determines the trusted restore checkout. Never supply the long-term
identity to the host or to `restore.sh`. In the operator's private Bash session,
set the identity file path, selected ciphertext path and public restore recipient:

~~~sh
set -o pipefail
age --decrypt --identity "$BACKUP_IDENTITY" "$SELECTED_BACKUP" | \
  age --encrypt --recipient "$RESTORE_RECIPIENT" --output paperclip-hermes-staged.tar.age
~~~

Copy only that staged ciphertext to the fresh host with `scp` over your Tailscale
SSH access (`tailscale file cp` does not work: a tagged node is not a file-sharing
target without a separate grant), and install it root-only. Substitute the staged
ciphertext's filename in the transfer command:

~~~sh
# On the operator device:
scp paperclip-hermes-<timestamp>-<id>.tar.age <admin user>@<restore host>:recovery.tar.age
# On the restore host:
sudo install -m 0600 -o root -g root ~/recovery.tar.age /var/tmp/recovery.tar.age
rm ~/recovery.tar.age
~~~

~~~sh
# The ciphertext below has been re-encrypted to the ephemeral recipient.
sudo bash restore.sh --fenced --archive /var/tmp/recovery.tar.age \
  --identity /run/paperclip-hermes/restore.key --staged \
  --target /opt/software-factory/restored --hostname "$RESTORE_HOSTNAME" \
  --work-dir /data
sudo rm -f -- /run/paperclip-hermes/restore.key
~~~

`--staged` requires the identity under `/run` and removes it on success or failure,
and with it an archive in `/data/restore-staged`, which only that identity opens.
`--verify-only` decrypts the archive and makes every check that a restore makes before its
import: the manifest, every payload hash, the archived kit code against this kit, the image
pins, the settings and the target directory. It also requires what `--activate` needs: an
unmodified kit at a known commit with a private `.secrets`. It does not check that the Compose
project is new, so you can run it beside the present one. It creates no project, starts no
service, and leaves the target, the records and the one-use identity as they are. It still
requires `--fenced`, and the target of the restore that follows. Local offline drills use throwaway identities and may
omit `--staged`.

`--activate` makes the installed kit run the restored system (issue 127). The kit
that runs the restore must be unmodified, at a known commit, and prepared
(`bootstrap.sh --prepare-only`), and the project must be `paperclip-hermes`, the only
one `sfctl` manages. After the import it puts a complete new `.secrets` in place with
one rename and starts the services from it. The previous `.secrets` stays beside it as
`.secrets-previous` until the restore is complete; a failure or `sfctl recover` puts it
back. Then that copy is deleted and the `--target` directory, which only held a second
copy, is emptied. `ph-restore` always uses it: `sfctl`,
the backups and upgrades act on the installed kit and would otherwise start the
restored project with the secrets generated when the host was prepared. Without
the flag the services run from `--target`, and you use that directory's `sfctl`.

Restore evidence: `--backup-id <32 hex>`, `--blob backups/paperclip-hermes-<UTC>-<32 hex>.tar.age`
(or `backups/migrated/<64 hex>.age`, an archive ph-vault-move re-encrypted)
and `--vm-id <ARM VM ID>` go together (a partial set fails before any work). They are the
restore job's claim of which backup this is and which VM it runs on; the archive itself does
not carry the backup ID. After a successful restore the kit writes
`/data/paperclip-hermes/last-restore.json` (`protocol`, `backup_id`, `blob`, `vm_id`, `activated`,
the same `completed_at` as `last-op.json` and, with `--activate`, `volumes_sha256`: a digest of
the restored volumes' names and creation times), also while an unresolved upgrade keeps `last-op.json`.
Backups, upgrades and verifications never touch it, so it survives the backups that overwrite
`last-op.json`. Every full restore removes it just before its first data change: a restore that then
fails, or has no evidence flags, leaves no record, because the old one would name replaced data. A
restore refused before that point keeps it, and a restore refused before any change (for example
because the project already exists) keeps `last-op.json` too. `sfctl status` always reports a
`last-restore` key (`null` when the file is absent); the workflows use that key to recognize a kit
that records restore evidence. A repeated `ph-restore` uses the record to continue after the import
when `activated` is true and `sfctl restore-check` confirms the volumes, and ph-move authorize checks it against the fence backup.

`sfctl status` also reports `docker-volumes`: `true` when any Docker volume exists, `false` when none
does, and `null` when Docker does not answer. All application data is in volumes, so ph-teardown
removes a host without a final backup only at `false`, and only when no backup or restore record exists. A join
record (`join-started`) is allowed only when the install's receipts show the same join.

The target must not exist yet (it is created root-only, mode 0700) or be an
empty root-owned 0700 directory, and every parent must be root-owned and not
group- or other-writable (so not under /var/tmp). Replace the example destination
hostname with the new host's actual MagicDNS FQDN. The hostname is the only Compose setting changed by the restore option
(restore also adds `KIT_MESSAGING_OFF=1`, below);
all signing secrets, agent JWT secret, master key, database password, gateway
key and dashboard authentication values remain original. The destination mount
guard comes from the preparation host, never from the backup. Reconfigure
Tailscale Serve to the new host as in the setup section, and redo sign-ins.

Restore decrypts and validates the complete bundle before creating application
volumes. It refuses an existing project or nonempty destination volume, restores
the database with stop-on-error checks, imports Hermes with --force --keep-host
--messaging-off and starts the stack only after the journal matches. Hermes's
best-effort post-import service revival is suppressed in its one-shot container.
Database restore commits statements separately to stay within PostgreSQL's
lock budget for Paperclip's schema. A failed restore leaves applications stopped;
partial data is never started.
The temporary rollback ZIP made by --keep-host is removed on success or failure.
The root config.yaml is rewritten from this kit's hermes-config.yaml at every
start, so no archived setting reaches it. That alone would not keep messaging
off: with no `enabled` switch in the config, Hermes starts a bot from any
credential it finds in the environment, such as a token in the restored home's
`.op.env`, and import's --messaging-off covers only bots whose token is in a
profile's `.env`. Restore therefore adds `KIT_MESSAGING_OFF=1` to
`.secrets/compose.env`. While it is set, every start writes
`platforms.<id>.enabled: false` for every messaging platform Hermes knows into
the root config.yaml and every named profile's config.yaml; a profile also gets
the platforms of plugins installed only in it (listed in its own plugin scope)
and every platform that already has a block in its config (an explicit disable
that environment credentials cannot override), so the restored agent answers on
no platform beside the source host, however often it restarts. Tokens and other
settings stay in place. There is no automatic messaging cutover: once the source
host's bots are off, remove the `KIT_MESSAGING_OFF=1` line from
`.secrets/compose.env`, run `docker compose --env-file .secrets/compose.env up -d
hermes`, and switch each named profile's bots back on on its Messaging page (the
root's bots start again from their credentials). A failure removes staging and
takes down the partial project's containers, one-off `run` containers
included, and their anonymous volumes without deleting its named volumes.
Inspect those volumes deliberately; a retry must use a fresh project and empty
kit directory.

### Clear a restore

A restore that was cut off (power loss, a killed run) shows `service-op` with
`operation: restore`, `phase: running` in `sudo ./sfctl status`. Run
`sudo ./sfctl recover`, or run the restore again with a new identity and archive: both first
remove what the interrupted one left. If it was cut off before its import, the restore
then continues normally. If the import had started, its volumes are kept and every new
restore into the project is refused until you delete them.

A `ph-restore` that stops with `host-restored` found a restore that is complete. To put
another backup on that host, or to repeat a restore that was made without `--activate`,
clear it in the same way.

The next commands delete the restored data of the project `paperclip-hermes` on this
host. Use them only on a host that you are restoring, never on one whose data you need:

~~~sh
sudo ./sfctl status      # service-op must not show a running restore; last-op shows the restore
sudo docker ps --all --filter label=com.docker.compose.project=paperclip-hermes
# After a failed or cut-off restore the list is empty. After a complete one it shows the
# running applications: the next line removes them.
sudo docker ps --all -q --filter label=com.docker.compose.project=paperclip-hermes | xargs -r sudo docker rm --force --volumes
sudo docker volume ls -q --filter label=com.docker.compose.project=paperclip-hermes | xargs -r sudo docker volume rm
sudo docker network ls -q --filter label=com.docker.compose.project=paperclip-hermes | xargs -r sudo docker network rm
sudo ./sfctl restore-clear
~~~

`restore-clear` checks that nothing of the project is left and then removes the records of
the restore. Do not skip it: without it `ph-restore` still refuses the host with
`host-restored`. If the restore was made without `--activate`, also delete its `--target`
directory: it holds the restored secrets, and a new restore needs an empty target.

A **backup** that was cut off shows `operation: backup`, `phase: running` under `service-op`.
Run `sudo ./sfctl recover` first: it starts the same containers again. If it fails because a
container is gone or a service cannot become healthy, nothing can be backed up or restored
until you delete the project with the commands above. Then `restore-clear` closes that backup too.
Those commands delete the present data, so first check a backup that you can restore.

A kit up to release 0.9.0 has no `restore-clear`. Such a kit also records a
`restore.sh --verify-only` run as a complete restore. When `sudo ./sfctl status` shows
`"operation": "restore"` under `last-op`, and the `docker ps`, `docker volume ls` and
`docker network ls` commands above list nothing, remove the two records by hand:

~~~sh
sudo rm -f /data/paperclip-hermes/last-restore.json /data/paperclip-hermes/last-op.json
~~~

Then restore again.

Let the one-day read grant expire or revoke its user-delegation key when needed,
and remove any remaining ephemeral runtime identity after the drill,
including on failure. Leave the nightly timer disabled on the drill host; neither
its units nor the upload SAS are installed/restored automatically. On the chosen
replacement host, install the timer and supply a new host-only upload SAS through
the installation steps above. No stored SAS or private age identity is in the
recovery archive.

### What is not recovered

- After every supported restore, sign the Claude subscription agent in again
  through the wrapper. Restore requires a fresh Compose project with no
  existing containers, volumes or networks; it refuses reuse of an existing
  `claude_auth` on the same host/project. A fresh host, or a fresh project on
  the same host, creates it empty. The restore volume override retains its
  mount but imports no Claude credential. After an upgrade rollback the
  volume is left as it is, never captured or restored. The O-1 setup-token
  exception in [Billing path per agent](#billing-path-per-agent) is database
  state and can return from backups; revoke it in the Claude account.
- OAuth logins must be redone, including actual Paperclip Runner/provider sessions.
  Saved credentials in the filesystem are not evidence of a valid external login.
- Unpushed worktrees in the SSH sandbox, external workspaces and changes made
  after the recovery point are not recovered. The captured Paperclip home may
  contain local checkouts, but does not guarantee their external paths or
  in-flight work can be resumed. Push work before the pause when practical.
- Browser profiles and browser credentials, excluded Hermes caches/checkpoints,
  downloaded runtimes and tools must be recreated. Hermes backup omits symlinks.
- Host OS/packages, Docker image layers, /etc/fstab, tailnet enrolment, cloud
  resources, external storage/services and provider-hosted sessions are outside
  this recovery set. Prepare a new host; never copy a tailnet node identity blindly.

For pilot check 8, record the recovery point and elapsed restore time. Verify the
known issue, attachment, pending approval signature, agent instruction, Hermes
memory/session, original secrets and CA. Reconcile both applications' in-flight
run IDs, branch head and PR before submitting anything. Then use the operator's
fixture to show one new task produces exactly one PR. Local verification below
covers durable recovery mechanics, subject to its stated profile limits; it
cannot establish those external effects or the pending-approval and attachment
application checks.

### Local verification without external credentials

On a disposable Linux Docker host with enough disk/memory, run from this kit:

~~~sh
shellcheck backup.sh restore.sh bootstrap.sh block-metadata.sh upgrade.sh health.sh join-tailnet.sh sfctl container/*.sh tests/e2e-backup-restore.sh
python3 -B -m unittest discover -s tests
# From the repository root, run the container acceptance suite:
(cd ../../.. && sudo env "PATH=$PATH" bash ci/kit-e2e.sh)
~~~

The container acceptance suite runs a real upgrade with forced candidate health failure
and data rollback, a failing dump that must leave the old stack healthy, and a
backup under a previous fixture commit that is rejected by a different commit
and then restored through the backup's own commit. It also checks Tini signal
forwarding, checks with real systemd slices that a memory limit stops only a process of
the same application, fences a candidate-only writer sharing an original volume, and
upgrades and rolls back a restored install through a fresh previous checkout.
The `kit-e2e`
job of CI runs these on a Docker-capable Ubuntu runner. The fixture releases use
the pinned Paperclip/PostgreSQL/Caddy stack without cloud, tailnet, GitHub or
model credentials. Hermes-only and combined profile sequencing are covered by
unit tests; live Hermes and cloud control probes remain deployment release gates
in the ADR. The suite requires root and a disposable host with no live
`paperclip-hermes` project; it creates and deletes that project and its volumes.

The legacy `tests/e2e-backup-restore.sh` combined-profile drill needs its fixture
migrated to the kit's separate application secret files before it can run again;
its former direct invocation is not a passing acceptance command. Its
remaining coverage must still be verified for the combined pilot: the drill
creates throwaway credentials and an age key, backs up to a private
local directory, removes the source project's containers to fence it, and
restores into a second Compose project using only the ciphertext. It checks a
known Paperclip issue, Hermes session/memory, agent instruction, original secrets,
CA and messaging switched off in the root and a named profile. It publishes no host ports and makes no
model call. Images/build dependencies still need registry/package network access.
The dedicated test dashboard subnet is 172.29.245.0/24; use a disposable host
where it is free. The test removes its two projects, volumes and temporary files
on exit; KEEP_DRILL=1 retains them for inspection. Never run it against a live
kit project or supply real credentials. These legacy checks describe the
combined recovery acceptance target; the current Paperclip-only suite does
not establish the Hermes memory/session or named-profile checks.

Pinned source contracts and limitations are recorded in
[recovery-sources.md](recovery-sources.md).

## Upgrade recovery

The deployment workflow must complete the fresh off-site backup and Terraform
apply before calling `upgrade.sh <approved-workflow-sha> --run-id <id>`.
`backup.sh`, `restore.sh`, `upgrade.sh` and all `sfctl` mutations share the root-only
`/run/paperclip-hermes/op.lock`; contention refuses the operation.
Run IDs must contain 1–255 ASCII letters, digits, underscores or hyphens. An
existing rollback path (including a symlink) is rejected before changing the
journal; use a fresh ID for every upgrade attempt, including after a rollback.

### Pre-WP3 migration

"WP3" is the change that gave the kit its locked upgrade and recovery commands
([pull request 17](https://github.com/agenticcodingops/software-factory/pull/17)). Every release has
it, from v0.1.0 on. This part is only for a server with an older kit, from before the first release.

The previous commit must provide a working `kit-control.py recover-locked`.
Upgrade checks that command in the immutable previous checkout before creating
the rollback point or stopping writers. Pre-WP3 kits are refused; there is no
supported in-place data migration from them through `upgrade.sh`.

For the first WP3 deployment, stop and disable the legacy schedulers and writers,
take and verify a backup using that legacy kit's own recovery procedure, and
retain the old checkout and data disk as the legacy recovery environment.
Provision a fresh host and empty volumes using this README's bootstrap procedure,
configure credentials and validate the WP3 stack before switching traffic and
enabling scheduling. Keep the legacy host fenced throughout the cutover.
WP3 restore does not accept legacy bundles; this clean-install migration starts
with empty application state. If existing state must be carried forward, keep
the legacy deployment until a separately rehearsed application data migration
is available. Once the WP3 baseline is healthy, take its first WP3 backup;
subsequent upgrades can use the rollback protocol below.

### Supported upgrade sequence

The upgrade refuses unless available space is at least 2.2 times the sum of
volume bytes and the database dump estimate. It then creates `/data/rollback/<run>`
(root 0700): stop installed application writers, dump the live PostgreSQL, stop
PostgreSQL **only after the dump succeeds**, then archive all stopped volumes.
The rollback point records hashes, the previous commit and image pins. Hermes-only
skips database operations. A failed dump restarts the previously running stack
with a health wait, aborts before archives or candidate installation and alerts
if restart also fails.

The candidate is fetched by full commit SHA from the repository that
`/etc/software-factory-source` names, or from `agenticcodingops/software-factory` when
that file does not exist. It is pulled by digest and started with Compose's health
wait. A failed candidate health check activates the previous
checkout first and invokes its rollback implementation, restoring its data and
checking health again. Failed rollback stops the stack and emits an `ops-alert`
referring to the last off-site backup receipt. Healthy candidates retain a
`healthy-awaiting-handoff` journal; another upgrade is blocked until the approved
deployment finishes handoff or rolls back. An approved `ph-deploy
finalize_handoff=true` first removes the target's recovery tags, then runs
`sfctl complete-upgrade` (issue 83 P-E), which marks the journal `complete` and
lets backups and the next upgrade proceed. It then deletes the rollback points of
older upgrades and keeps the one of the upgrade it completed, until the next
upgrade completes. A failed deletion never fails the completion and opens no
alert issue: the command prints a `Warning:` line on the host, which `ph-deploy`
does not show. The next completed upgrade tries again. Running `ph-deploy
finalize_handoff=true` again does not. To try again sooner, run the same `sfctl
complete-upgrade` command by hand, as long as `last-op` in `sfctl status` is still
this upgrade; the next backup replaces it.

It deletes a point only when the point's own `rollback.json` proves that it
belongs to another upgrade of this project and is older than the completed
upgrade's point. Everything else in `/data/rollback` is kept, and the command
prints how many entries it kept:

- standalone points (`backup-restore.py rollback-point create`);
- points that are newer, were moved or renamed, or belong to another project;
- directories without a readable, valid `rollback.json`, such as the rest of an
  interrupted upgrade preparation, and any other file, link or directory.

The kit never removes these. The operator does, with
`sudo rm -r /data/rollback/<name>`, when no upgrade is unresolved and the entry is
no longer needed. If the completed upgrade's own point is missing or not valid,
nothing is deleted. Every upgrade still needs 2.2 times the volumes free. Do not
delete the point of an unresolved handoff by hand.

Backups refuse an unresolved upgrade so their kit provenance cannot describe
the previous checkout while capturing candidate data. Local Hermes and Sandbox
builds use a fingerprint of the kit commit and code as their image tag; candidate builds cannot
overwrite the previous kit's images used by a startup-only recovery retry.
Before capture, upgrade tags the actual installed builds with those references,
including builds started under fallback tags by an older upgrader.

`health.sh` prints one JSON line under 4 KB and exits nonzero for a failed check.
It covers installed Compose service health, Paperclip through Caddy, Hermes's
TLS-verified 401 through Caddy, metadata DROP rules/counters, IPv6-off policy,
the migration journal and Tailscale Serve. No credential or application log is
included in its output.

For an approved manual recovery of an interrupted upgrade, the same protocol
is exposed by these entrypoints (the journal identifies the previous commit and
rollback point):

```sh
sudo ./sfctl upgrade "$APPROVED_KIT_SHA" --run-id "$RUN_ID"
# Equivalent upgrade entrypoint:
sudo ./upgrade.sh "$APPROVED_KIT_SHA" --run-id "$RUN_ID"
# Recovery uses the journal; --point can select its retained rollback point:
sudo ./upgrade.sh recover --point "/data/rollback/$RUN_ID"
# Equivalent journal-based rollback:
sudo ./sfctl rollback
sudo /opt/software-factory/current/health.sh
sudo /opt/software-factory/current/sfctl status
```

`sfctl complete-upgrade <sha> --operation-id <hex64>` ends the rollback window of
a manual upgrade. It refuses unless the journal is an upgrade at
`healthy-awaiting-handoff` whose candidate SHA and operation ID (`operation_id`
in `sfctl status`) match the arguments, the installed kit is that commit and
unmodified, and the stack is healthy; a refusal leaves the journal unchanged.
It keeps every operation field, adds `completed_at`, prints
`{"journal":"complete"}`, and an identical rerun exits 0. It then deletes the
rollback points of older upgrades as described above.
Never run it by hand on a workflow-managed target that still has
`sf-recovery-sha`/`sf-recovery-until` tags: a later dispatch at the recovery SHA
would route to rollback, which a completed journal can no longer serve. Use
`ph-deploy finalize_handoff=true` there; it removes the tags first.

A local rollback point contains unencrypted database and volume state. Keep it
root-only and retain the independent off-site backup; it does not replace the
fenced fresh-host restore contract above.

## Sources

- Paperclip [tagged deployment environment](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/docs/deploy/environment-variables.md),
  [Docker guide](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/docs/deploy/docker.md),
  [storage](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/docs/deploy/storage.md),
  [GitHub credential selection](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/server/src/services/heartbeat/execution-configuration.ts),
  [broker Git environment](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/packages/adapter-utils/src/github-launcher.ts),
  and [trusted-origin derivation](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/server/src/auth/better-auth.ts).
- Hermes [v0.23.4 Docker guide](https://github.com/NousResearch/hermes-agent/blob/v0.23.4/website/docs/user-guide/docker.md),
  [SSH backend/configuration](https://github.com/NousResearch/hermes-agent/blob/v0.23.4/website/docs/user-guide/configuration.md)
  and [security guide](https://github.com/NousResearch/hermes-agent/blob/v0.23.4/website/docs/user-guide/security.md).
- Docker [Ubuntu installation](https://docs.docker.com/engine/install/ubuntu/),
  [daemon data directory](https://docs.docker.com/engine/daemon/#daemon-data-directory),
  [iptables user rules](https://docs.docker.com/engine/network/firewall-iptables/)
  and [local logging](https://docs.docker.com/engine/logging/drivers/local/).
- Caddy [internal TLS](https://caddyserver.com/docs/caddyfile/directives/tls#internal),
  Tailscale [Serve](https://tailscale.com/kb/1242/tailscale-serve) and
  [policy syntax](https://tailscale.com/kb/1337/policy-syntax).

- Claude integration sources, pinned Paperclip v2026.1214.0:
  [image and HOME](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/Dockerfile),
  [CLI config schema](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/packages/adapters/claude-local/src/server/config-schema.ts),
  [adapter docs](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/docs/adapters/claude-local.md),
  [adapter overview](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/docs/adapters/overview.md),
  [CLI execution](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/packages/adapters/claude-local/src/server/execute.ts),
  [config resolution and remote seeding](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/packages/adapters/claude-local/src/server/claude-config.ts),
  [ACP implementation](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/packages/adapters/claude-local/src/server/acp.ts),
  [managed AI connections](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/server/src/services/ai-connection-runtime.ts)
  and [wake scheduling](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/server/src/services/heartbeat/scheduling.ts).
- Claude/Paperclip current docs, checked 2026-12-06 (supplied facts; not
  checked on a real host):
  [classic adapter](https://docs.paperclip.ing/reference/adapters/claude-code/),
  [Runner](https://docs.paperclip.ing/reference/adapters/paperclip-runner/),
  [heartbeats/routines](https://docs.paperclip.ing/guides/projects-workflow/routines/),
  [discussion caution](https://github.com/paperclipai/paperclip/discussions/1163),
  [authentication](https://code.claude.com/docs/en/authentication),
  [setup](https://code.claude.com/docs/en/setup),
  [update environment](https://code.claude.com/docs/en/env-vars),
  [legal guidance](https://code.claude.com/docs/en/legal-and-compliance),
  [Consumer Terms](https://www.anthropic.com/legal/consumer-terms),
  [cloud sessions](https://code.claude.com/docs/en/claude-code-on-the-web),
  [scheduled tasks](https://code.claude.com/docs/en/routines),
  [spend limits](https://platform.claude.com/docs/en/api/rate-limits)
  and [workspaces](https://platform.claude.com/docs/en/build-with-claude/workspaces).
