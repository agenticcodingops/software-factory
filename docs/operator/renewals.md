# Renew what expires

Two things end 30 days after you made them: the GitHub token of the agents and the expiry date of the server. Do both on the same day.

**Before you begin:** finish [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step) of the install. You need the login of
`<machine-user>` on GitHub, and you must be able to approve a `production` run. The words in `<...>` are your own values: see [Values you will use](first-install.md#values-you-will-use) and [Words that all pages use](README.md#words-that-all-pages-use).

## Renew the GitHub token

The token of `<machine-user>` expires after 30 days. From 7 days before that, `ph-ops` keeps an issue
`token-expiry: <target>` open. Renew the token then, after B6 is done. The token is in two places, on
the host and in Paperclip, and you must replace both before you delete the old one:

1. Sign in to GitHub as `<machine-user>` and create a new token exactly as in
   [Application accounts](first-install.md#application-accounts). Keep the old one for now.
2. Store it on the host. Start the host with `ph-power` first if it is off:

   ```sh
   tailscale ssh admin@<host-dns-name> -t sudo /opt/software-factory/current/sfctl secret set github-token
   ```

   Paste the token at the prompt `Secret:` and press Enter. The prompt shows nothing while you paste. Expected: the command
   ends without a message. If it prints an error, do not go on: solve it
   ([B3a](first-deploy.md#b3a-set-the-two-secrets-and-start-run-2) says what the errors mean), and run the command again until it ends
   without a message.

3. If you use the coding agent in Paperclip, replace the token in Paperclip's GitHub connection too
   ([kit README](../../hosting/paperclip-hermes/kit/README.md#private-https-and-operator-sign-in), step 6).
   Nothing on the host updates that copy, and `ph-ops` does not check it.
4. Restart the apps, because they keep the old token until then. Start the server with `ph-power`, also if it is on. The backup of
   this run restarts the app containers:

   ```sh
   gh workflow run ph-power.yml --repo <org>/<instance-repo> --ref main -f target=<target> -f action=start
   ```

   When the run is green, check that every app container is younger than the new token:

   ```sh
   tailscale ssh admin@<host-dns-name> sudo docker ps --format "'{{.Names}} {{.Status}}'"
   ```

   Expected: for the containers of `paperclip`, `hermes` and `sandbox`, the `Up` time is shorter than the time since step 2. If a
   container is older, keep both tokens and report it.
5. Check that the new token can push from every app you installed. With Paperclip, let a coding run push a
   branch to `<fixture-repository>`: this tests the copy in Paperclip. With Hermes, ask Hermes to push a
   branch there: this tests the copy on the host. Do not go on until each push works.
6. Only then delete the old token on GitHub. The next `ph-ops` run closes the issue.

## Renew the server's expiry date

The server has an expiry date, so that a server you forget does not cost money for ever. It is 30 days after
the last `ph-deploy` run that ended well. From 3 days before it, `ph-ops` keeps an issue `expires: <target>`
open. After the date, every `ph-ops` run stops the server, also one with [`always_on`](always-on.md).
Nothing is deleted, and you can still renew.

To renew, deploy the same release again, even if nothing else has to change:

1. Check that it is more than 150 minutes before `shutdown_time`.
2. Start the workflow and approve it, as in [B2](first-deploy.md#b2-dispatch-and-approve). The server can be off: the run
   starts it, and stops it again at the end.

   ```sh
   gh workflow run ph-deploy.yml --repo <org>/<instance-repo> --ref main -f target=<target>
   ```

   Expected: the run is green, its log has the line `expires: renewed to <date>`, and the issue closes.
3. [Renew the GitHub token](#renew-the-github-token) on the same day.
4. If the server has `always_on` and was off before the run, it is off again now. Start it with
   [`ph-power`](start-and-stop.md#start-it).

An upgrade, a finalize and a completed rollback also set a new date. `ph-power`, `ph-ops` and
`ph-rotate-age` do not.

**If the last upgrade is not finalized** (an issue `handoff-expired: <target>` is open), finish
[step 7 of the upgrade](upgrade.md#7-finalize) instead: it sets the new date and closes the upgrade.
The command above only sets the date and prints the handoff manifest again.

**If the run fails** with `the VM's expires tag was not renewed`, everything before that step is
done. Start the workflow again: the next run finishes it.

**Next:** [Updates and restarts](automatic-updates.md)
