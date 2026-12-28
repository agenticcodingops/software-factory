# Change a setting

Use this page to change the time zone, the stop time, the agents' repository, or the model or provider of Hermes.

**Before you begin:** the install is finished, also [B6](first-deploy.md#b6-hand-off-the-ops-callers-owner-trust-step), and the
[server is on](start-and-stop.md#start-it). The words in `<...>` are your own values: see [Values you will use](first-install.md#values-you-will-use) and [Words that all pages use](README.md#words-that-all-pages-use).

## Change a host setting later

After the install, a change on `main` alone does not reach these six settings on the server. No workflow writes them there again:

| Setting | How to change it |
| --- | --- |
| `timezone`, `shutdown_time` | step 1 below |
| `fixture_repository`, `hermes_model` | steps 1 to 3 below |
| `hermes_provider`, `hermes_azure_resource` | [Change the provider of Hermes](#change-the-provider-of-hermes) |

The size of the server is different: see [Change the server size](change-size.md). Do not change `apps` once the applications have
started: the health check then refuses the server.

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

During the install it is simpler. Until run 2 has written `sf-approved-sha`, each `ph-deploy` run gives the server the settings that
are on `main`.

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

7. Revoke the old key at the old provider. The old key is still on the server and in older backups. All copies become useless only when you revoke it.

With Azure OpenAI or Anthropic, every start of Hermes switches its plugins off and removes the logins of Claude and
ChatGPT plans. Named profiles of Hermes keep their own provider, key and plugins. Change them by hand
([kit README](../../hosting/paperclip-hermes/kit/README.md#choose-the-provider-of-hermes)).

**Next:** [Change the server size](change-size.md)
