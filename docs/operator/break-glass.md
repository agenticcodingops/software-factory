# You are locked out

Use this page when you cannot reach the server, or when you lost a login. If that is your problem now, go to
[First, look for a simple cause](#first-look-for-a-simple-cause), work from there to the bottom, and stop at the first thing that helps.
If you still install the server, do [Prepare now](#prepare-now-before-you-need-this-page) and come back when you need the rest.

**Nobody has run these steps on a real server yet.** The words in `<...>` are your own values: see [Values you will use](first-install.md#values-you-will-use) and [Words that all pages use](README.md#words-that-all-pages-use).

You have time. The workflows reach the server through Azure, not through your tailnet. So the backups, the
daily stop and `ph-power` go on while you are locked out. A server with
[`always_on`](always-on.md) has no daily stop: it runs on until you stop it with `ph-power`, or until its
expiry date or a cost limit.

## Prepare now, before you need this page

1. Save the GitHub [recovery codes](https://docs.github.com/en/authentication/securing-your-account-with-two-factor-authentication-2fa/configuring-two-factor-authentication-recovery-methods)
   in a place that you can reach without this computer.
2. Give the GitHub organization a
   [second owner](https://docs.github.com/en/organizations/managing-peoples-access-to-your-organization-with-roles/maintaining-ownership-continuity-for-your-organization)
   whom you trust. An owner can change the rules of the instance repository.
3. Make a Tailscale [passkey admin](https://tailscale.com/docs/reference/tailnet-passkey-admin).
4. Check that the backup key file and its passphrase open
   ([A9](first-install.md#a9-create-the-backup-key-age-key)).
5. Write down `<vm-id>`. With it, [Azure run command](#the-last-way-in-azure-run-command) works from any computer with your Azure login.

If this was a step of your install, go on with the [self-tests](live-checks.md#run-the-self-tests).

## First, look for a simple cause

1. Is the VM on? Start it with `ph-power` ([command](start-and-stop.md#start-it)).
2. On your computer, run `tailscale status`. It must show your computer with `<tailnet-login>`, and the server.
3. Does Tailscale print a link when you connect? Open it and sign in. The server asks for a new sign-in after
   at most 12 hours. That is normal.
4. Does the [Machines page](https://console.tailscale.com/admin/machines) show the server as `Connected`? If
   yes, and you still get no connection, the policy is the likely cause.

## The tailnet policy locks you out

The Tailscale admin console works in every browser, also when the policy blocks your devices. You must be an
Owner, Admin or Network admin of the tailnet.

1. In `<instance-dir>`, print the last policy that worked. The newest commit is the first line of the log:

   ```sh
   git switch main && git pull
   git log --oneline -- config/tailnet/policy.hujson
   git show <commit>:config/tailnet/policy.hujson
   ```

   If nobody changed the file on `main`, somebody changed the policy in the console: use the newest commit. If a
   change of the file locked you out, use the commit before it.
2. Open **Access controls** in the admin console. The editor is locked, because the install turns on
   [Prevent edits in the admin console](https://tailscale.com/docs/integrations/github/gitops). Select
   **Edit anyway**. You do not need to turn the lock off.
3. Save the present text in a file on your computer, for later.
4. Replace all of the text with the policy from step 1, and save. Tailscale runs the tests in the policy and
   refuses a policy that fails them.

   Expected: `tailscale ssh admin@<host-dns-name>` works again. If not, put the grant and the SSH rule for
   `<tailnet-login>` back as in [A13](first-install.md#a13-tailnet-baseline-and-hardening), step 2. Never add a rule
   that allows everybody.
5. Make `main` the same. **Until you do this, the next `ph-deploy` puts the policy of `main` back and can lock
   you out again.** Compare the file on `main` with the text that is **now** in the console,
   not with the old text from step 3. If they are the same, skip to step 6. Otherwise put the text from the console into `config/tailnet/policy.hujson` on a new branch, open a pull request, wait until `ph-plan`
   passes its policy check, and [review and merge](first-install.md#review-and-merge) it.
6. Check: the next nightly `ph-plan` run shows `module.tailnet.tailscale_acl.this: no-op` in its summary. Any
   other word there means that the console and `main` still differ.

**About importing the baseline again.** Before your first deploy, you can import the console policy with
[`ph-tailnet-import`](../../templates/instance/README.md#importing-the-tailnet-baseline) and then make the
hardening pull request again. After the first deploy, expect the import to stop with
`tailnet-import-refused`: it accepts only a plan without any change, and the Terraform state then holds an entry
that exists only in hardening mode (`live_read` in `hosting/paperclip-hermes/tools/sfwf/tailnet.py`,
`join_generation` in `hosting/paperclip-hermes/terraform/modules/tailnet/main.tf`). It changes nothing
([#187](https://github.com/agenticcodingops/software-factory/issues/187)). Use
step 5 instead.

## The last way in: Azure run command

[Run command](https://learn.microsoft.com/en-us/azure/virtual-machines/linux/run-command) runs a script on the VM
through Azure. It needs no tailnet and no SSH, only your Azure login as Owner.

**Know the risks first:**

- the script runs as **root**. A wrong command can destroy data, and nobody reviews it;
- never put a secret in the script, and never print one. The output appears on your screen;
- you see only the last 4,096 bytes of the output. You cannot answer a question, and you cannot stop a script;
- Azure runs one script at a time, and the workflows use the same way. Check first that no workflow runs for this
  target, and dispatch none meanwhile;
- the VM must be on and must reach the internet;
- **do not use it on a first install that has not finished.** It leaves a mark in Azure's Activity Log, and the
  workflow may then refuse to [remove the host without a backup](teardown.md#remove-a-first-install-that-stopped).

1. Look first. This changes nothing:

   ```sh
   az vm run-command invoke --ids <vm-id> --command-id RunShellScript \
     --scripts "systemctl is-active tailscaled; tailscale status" \
     --query "value[0].message" -o tsv
   ```

   Expected after about half a minute: the text between `[stdout]` and `[stderr]`. The first line is `active`.
   To look at the applications too, run it again with `--scripts "/opt/software-factory/current/sfctl status"`.
2. If `tailscaled` is not `active`, restart it with the same command and
   `--scripts "systemctl restart tailscaled; sleep 10; tailscale status"`. Then try `tailscale ssh` again.
3. If the server says that it is logged out, or somebody removed it from the tailnet, this release has no tested
   way to join it again. Take a backup with the same command and
   `--scripts "systemctl start paperclip-hermes-backup.service && echo DONE"`. Expected: `DONE`. Then report, or
   [make a replacement server](restore.md#cases-1-and-2-make-a-replacement-server). Step 2 there turns this server off
   and keeps it off. Do not skip it.

## When you are in again: close what you opened

1. In **Access controls** in the Tailscale admin console, read the whole policy once. Remove every rule that you added
   only to get in. Then do steps 5 and 6 of [the policy section](#the-tailnet-policy-locks-you-out) for that text.
2. Check that the console editor is locked again: it must offer **Edit anyway**. If it does not, turn
   **Prevent edits in the admin console** on, on the page **Policy file management** of the console
   ([how](https://tailscale.com/docs/integrations/github/gitops)).
3. If you used a computer that is not yours, run `az logout` and `gh auth logout` there, and sign out of GitHub, Azure and
   Tailscale in its browser. If you added it to your tailnet, remove it on the
   [Machines page](https://console.tailscale.com/admin/machines).
4. If you stopped the VM or turned a workflow off, start it or turn it on again.

> **Report back** ([without private names](README.md#how-to-report)): what locked you out, each command that you ran with run command, and its output without
> secrets.

## You lost the GitHub login

GitHub Support does not turn off two-factor authentication for you. Without a recovery method, the account is
[lost for good](https://docs.github.com/en/authentication/securing-your-account-with-two-factor-authentication-2fa/recovering-your-account-if-you-lose-your-2fa-credentials).

1. Sign in with a recovery code, a passkey or a security key. If you have none, start the recovery on that GitHub
   page. It can take three business days.
2. While you wait, nobody can approve a `production` or `restore` run if you are the only reviewer. So there is no
   deploy, no upgrade and no teardown. The scheduled backup and the daily stop need no approval and go on. A server
   with `always_on` has no daily stop: `ph-ops` stops it at its expiry date, because nobody can approve the renewal.
   To save money you can stop the VM with `az vm deallocate --ids <vm-id>`. This takes no backup first.
3. If the account is lost, another owner of the GitHub organization can still manage the repository. But the lost
   login is the operator and the reviewer in the configuration, and this release has no tested way to replace it. Stop and
   report. Your data is safe: the backups are in your own Azure subscription, and `az` and the
   [backup key](restore.md#find-and-download-the-backup) open them without GitHub.

If somebody else may have the login, end its sessions and change the password first. Then check the last merges in
the instance repository, and reject every run that waits for approval.

## You lost the Tailscale login

1. Recover the account that you sign in with (GitHub, Google, Microsoft). Tailscale has no password of its own.
2. If that is not possible, sign in to the admin console as another admin of the tailnet, or with the
   [passkey admin](https://tailscale.com/docs/reference/tailnet-passkey-admin) that you made before.
3. If nobody can sign in as an admin,
   [contact Tailscale support](https://tailscale.com/docs/reference/user-roles). They help when the owner account is
   lost.
4. A new login has no access to the server, because the policy names only `<tailnet-login>`. Change
   `tailnet_operator_login` first and the policy second, in two pull requests: see
   [Importing the tailnet baseline](../../templates/instance/README.md#importing-the-tailnet-baseline), "To change the
   operator later". Until the second one is deployed, Azure run command is the only way in.

**Next:** if the server or its data is lost, [Get a working server back](restore.md)
