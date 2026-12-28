# Change a setting of the server

Use this page to change the time zone, the stop time, the agents' repository, or the model or provider of Hermes.

**Before you begin:** the install is finished, and the [server is on](start-and-stop.md#start-it). Placeholders are the ones in [Values you will use](first-install.md#values-you-will-use); `<host-dns-name>` and `<vm-id>` are in
[Words that all pages use](README.md#words-that-all-pages-use).

## Change a host setting later

Until run 2 has written `sf-approved-sha`, each dispatch gives the host the settings that are on `main`.
Do not change `apps` once the applications have started: the health check then refuses the host.
After that, no workflow changes these settings on the host: `timezone`, `shutdown_time`,
`fixture_repository`, `hermes_model`, `hermes_provider` and `hermes_azure_resource`. For the last two, see
[Change the provider of Hermes](#change-the-provider-of-hermes). The size of the server is different: see
[Change the size](change-size.md). To change one of the first four settings after B6:

1. Change it in the configuration on `main`, so that both places agree. For `timezone` and
   `shutdown_time`, see [A12](first-install.md#a12-commit-the-instance-configuration) and stop here: it
   names the host file and the command.
2. For `fixture_repository` and `hermes_model`, open a shell on the host with `tailscale ssh admin@<host-dns-name>`. Edit
   `FIXTURE_REPOSITORY` or `HERMES_MODEL` with
   `sudo nano /opt/software-factory/current/.secrets/compose.env`. Write no quotes and no spaces.
3. Apply it. This restarts the applications that use the setting:

   ```sh
   sudo bash /opt/software-factory/current/bootstrap.sh --non-interactive /data
   ```

   Expected: the last line starts with `Stack started.`

## Change the provider of Hermes

Hermes can use OpenAI, Azure OpenAI or Anthropic. The last two need a release later than v0.10.1, and they
have offline tests only: no live call is recorded yet. Follow the steps in this order. The nightly backup
fails when the key of the chosen provider is missing.

1. Check that no upgrade is open: the VM has no tag `sf-recovery-sha`
   ([how](upgrade.md#1-get-the-new-release), item 2). Otherwise finish the upgrade first.
2. Create the new key as in [Application accounts](first-install.md#application-accounts). Change
   `hermes_provider`, `hermes_azure_resource` and `hermes_model` in `config/instance.tfvars.json` on `main`
   ([A5](first-install.md#a5-fill-in-the-instance-configuration)).
3. On the host, store the new key. The name is `openai-api-key`, `azure-openai-api-key` or
   `anthropic-api-key`:

   ```sh
   sudo /opt/software-factory/current/sfctl secret set <name>
   ```

4. Edit the settings with `sudo nano /opt/software-factory/current/.secrets/compose.env`. Write no quotes
   and no spaces:

   | Provider | `HERMES_PROVIDER` | `HERMES_AZURE_RESOURCE` | `HERMES_MODEL` |
   | --- | --- | --- | --- |
   | Azure OpenAI | `azure-openai` | the name before `.openai.azure.com` | the name of your deployment |
   | Anthropic | `anthropic` | remove the line | a Claude model |
   | OpenAI | remove the line | remove the line | an OpenAI model |

5. Apply it:

   ```sh
   sudo bash /opt/software-factory/current/bootstrap.sh --non-interactive /data
   ```

   Expected: the last line starts with `Stack started.` Then ask Hermes something in the browser.
6. Start a backup, so that the newest one has the new key:

   ```sh
   sudo systemctl start paperclip-hermes-backup.service
   ```

7. Revoke the old key at the old provider. The old key is still on the host and in older backups. Only
   revoking it makes all copies useless.

With Azure OpenAI or Anthropic, every start of Hermes switches its plugins off and removes the logins of Claude and
ChatGPT plans. Named profiles of Hermes keep their own provider, key and plugins. Change them by hand
([kit README](../../hosting/paperclip-hermes/kit/README.md#choose-the-provider-of-hermes)).

**Next:** [Change the size](change-size.md) · [Operator pages](README.md)
