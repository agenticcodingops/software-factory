# Updates and reboots that happen by themselves

This page says what the server updates by itself, when it can reboot, and what to do when an update fails.
Placeholders are the ones in [Values you will use](first-install.md#values-you-will-use); `<host-dns-name>` and `<vm-id>` are in
[Words that all pages use](README.md#words-that-all-pages-use).

## The server can reboot at night

This is true for every server, with or without `always_on`. Ubuntu installs security updates by itself. Some of them work only after
a reboot. Then the server reboots at **04:00** in its `timezone`, only on a day when an update needs it. The apps are away for some minutes
and start again by themselves. Nobody has tested this on a real server yet.

- A server that is off at 04:00 does not reboot. Its next start loads the update.
- If the nightly backup starts between 01:01 and 04:15, the reboot comes 3 hours after the start of the backup.
- **While a backup, a restore or an upgrade runs at that time, the server does not reboot.** It tries again the next night. The same
  is true for every other `sfctl` command that changes something. One that crashed does not stop the reboot.
- To stop the reboots, run `tailscale ssh admin@<host-dns-name> -t sudo systemctl stop paperclip-hermes-reboot.timer`. They come back
  with the next start of the server, which also loads the update.
- A server that was installed with v0.11.0 or earlier does this only after you upgrade it to a later release and then run step 6 of
  [Switch it on](always-on.md#switch-it-on) once. You can do that without `always_on`. Until then, v0.11.0 can reboot in the middle of a backup, a
  restore or an upgrade that you started by hand. If the apps stay off after that, run
  `tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl recover`.
- A reboot that v0.11.0 already planned for the next night still comes, without the check. To cancel it, run
  `tailscale ssh admin@<host-dns-name> -t sudo shutdown -c`.
- If you go back to v0.11.0 or earlier, the check stays. It is gone if you then run `sfctl configure-host` of v0.11.0.

## Docker and Tailscale update by themselves

Ubuntu's automatic updates
[do not include other package sources](https://documentation.ubuntu.com/server/how-to/software/automatic-updates/#where-to-pick-updates-from),
and Docker and Tailscale come from their own. So the server updates these two itself, once a day. **Nobody has tested this on a real Azure
server yet**, and a new Docker version can be newer than the one that we tested.

- **When:** normally at 03:00 in its `timezone`, and always one hour before [the time of the reboot](#the-server-can-reboot-at-night). A server that is off at
  that time does it at its next start, before `ph-power` starts the apps. So `ph-power` can take some minutes longer.
- **What restarts:** nothing on a day without a new version. A new Docker version restarts all apps, and work that runs in them at that
  moment stops. A new Tailscale version closes your open connections.
- **While a backup, a restore, an upgrade or another `sfctl` command runs, the update waits for 10 minutes.** After that it tries again the next day.
  It also does nothing between an upgrade and its [finalize](upgrade.md#7-finalize).
- **After a new version, the server checks the health** for up to 10 minutes. If the update or this check fails, `ph-ops` opens the issue
  `host-update: <target>`.
- **What you see:** after each `ph-ops` run, the pinned Status issue has a line that starts with `updates:`. It shows when an update last ran to
  its end, how many packages you hold, if a restart waits, and if Ubuntu's own security updates are on. A restart that waits comes at night, or
  at the next start.
- **What is not updated here:** the apps themselves, PostgreSQL and Caddy. They come with [a later release](upgrade.md).

A server that was installed with v0.11.0 or earlier does this only after you upgrade it to a later release and then run step 6 of
[Switch it on](always-on.md#switch-it-on) once. You can do that without `always_on`.

**To update Docker only when you want it,** turn that part off. Tailscale still updates. The part is on at first, because a security fix for
Docker then does not wait for you, and because the update comes when normally nobody works:

```sh
tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl docker-updates off
```

`on` turns it on again. A new server starts with `on`. To keep the version of a single package, use `sudo apt-mark hold <package>`: the update
skips it. The `updates:` line shows the number of held packages, and `apt-mark showhold` shows their names.

**To update now,** choose a time when nobody works. If you turned Docker off, turn it on first. Then run this on the server:

```sh
sudo systemctl start --no-block paperclip-hermes-update.service
sudo journalctl -f -u paperclip-hermes-update.service
```

Your connection can stop when Tailscale restarts. Connect again and run the second command again. The first lines can come from an earlier run,
so look at their time. Expected: a new line `Up to date:` with the names of the packages. A line `Postponed to the next run:` means that no
new version was installed, also when `Finished paperclip-hermes-update.service` follows. The line gives the reason. If an earlier update was cut
off, this run can have finished it first and restarted the apps.

### If an update of Docker or Tailscale fails

The issue `host-update: <target>` is open. Nothing goes back to the old version by itself. The next run repairs an update that was cut off, and
tries again.

1. Check that the apps open. If they do not, run [`ph-power` with `action=start`](start-and-stop.md#start-it), also if the server is
   on. If the server cannot be reached, see [Break glass](break-glass.md#first-look-for-a-simple-cause).
2. Look for the reason on the server:

   ```sh
   sudo journalctl -u paperclip-hermes-update.service --since=-2d
   sudo /opt/software-factory/current/sfctl health
   ```

   - `Postponed to the next run: an upgrade, a backup or a restore is not finished`: finish it. For an upgrade, do its
     [finalize](upgrade.md#7-finalize).
   - `Postponed to the next run: a package source did not answer`: the lines above it show which one.
   - No lines: the update did not start. Do step 6 of [Switch it on](always-on.md#switch-it-on) again, then stop and start the server with `ph-power`.
   - The second command shows `"healthy":false`: the name with `false` shows what is wrong.
3. Try again with the commands under **To update now** above. If it fails again, report it, with these lines but without your names and addresses.

The next `ph-ops` run closes the issue when the server is good again.

**Next:** [Install a later release](upgrade.md) of the applications · [Operator pages](README.md)
