# Company data and AI providers

> Checked on 2026-12-26: the code against commit [`1b6b702c`](https://github.com/agenticcodingops/software-factory/commit/1b6b702c), and the vendors' pages behind the links. Terms, plans and regions change often: read them again before you decide. For current status, see the [README status table](../../README.md#status).

Read this page before you install, if a company's data or personal data will reach the agents. It says which contract, plan and region you need. **It is not legal advice**, and this project does not make you compliant with GDPR or any other law.

**Do not start with real data.** Nothing has run on a real server yet ([Limits](limits.md)). Use a pilot with data that you can lose.

## The short answer

- **Use a business contract, not a personal plan.** The AI provider receives every prompt of its agents. Its contract decides about training, storage and region, and this matters more than where the server is.
- **If the model must run in the EU, only one way fits Hermes today:** Azure OpenAI with a resource in an EU region and a **regional** deployment. An EU Data Zone is not enough for a strict "EU only" rule: it can also use Norway and Switzerland ([details](#the-region-of-the-server-is-not-the-region-of-the-model)). Azure OpenAI has offline tests only in this kit.
- **Your Azure subscription holds the database, the files and the backups.** You choose the account, the region and who has access.

## Compare the providers

| Provider | Contract | Training | Storage at the provider | Where the model runs |
| --- | --- | --- | --- | --- |
| **ChatGPT Free, Plus, Pro** | Personal terms. We found no data processing addendum (DPA). The [terms for Europe](https://openai.com/policies/eu-terms-of-use/) allow business use | [May be used](https://help.openai.com/en/articles/5722486) until you turn it off, **Codex tasks included** | Chats stay [until you delete them](https://help.openai.com/en/articles/8983778), then up to 30 days. That page does not name Codex tasks | We found no choice of region |
| **ChatGPT Business, Enterprise** | Business terms, [with a DPA](https://openai.com/enterprise-privacy/) | [Not by default](https://openai.com/enterprise-privacy/) | An admin decides. Deleted chats go within 30 days, with exceptions | A choice of region is [for eligible Enterprise customers](https://openai.com/business-data/). The page does not name Business |
| **OpenAI API** | Business terms, [with a DPA](https://openai.com/enterprise-privacy/) | [Not by default](https://developers.openai.com/api/docs/guides/your-data) | Logs against abuse [up to 30 days](https://developers.openai.com/api/docs/guides/your-data), with exceptions. Some functions store more | A region such as the EU only [after OpenAI's approval](https://developers.openai.com/api/docs/guides/data-residency), and with another address |
| **Claude Free, Pro, Max, Ultra** | [Consumer Terms](https://www.anthropic.com/legal/consumer-terms). We found no DPA. **Not for business use** in the UK, the EEA and Switzerland ([ADR 0003](../adr/0003-hosting-options.md#before-you-use-a-claude-plan)) | [May be used](https://www.anthropic.com/legal/consumer-terms) until you turn it off | With training on, [up to 5 years](https://privacy.claude.com/en/articles/10023548), in a form that is not linked to you | We found no choice of region |
| **Claude Team, Enterprise** | [Commercial Terms](https://www.anthropic.com/legal/commercial-terms), which [contain the DPA](https://privacy.claude.com/en/articles/7996862) | [Not by default](https://privacy.claude.com/en/articles/7996868) | [In the US](https://privacy.claude.com/en/articles/7996890). That page names Enterprise and the API, not Team | The US, Europe, Asia or Australia, [by default](https://privacy.claude.com/en/articles/7996890). Some Enterprise customers can choose |
| **Anthropic API** | The same as Claude Team | [Not by default](https://privacy.claude.com/en/articles/7996868) | [In the US](https://platform.claude.com/docs/en/manage-claude/data-residency), usually [up to 30 days](https://privacy.claude.com/en/articles/7996866), with exceptions | [Global, or only the US](https://platform.claude.com/docs/en/manage-claude/data-residency). There is no EU choice |
| **Azure OpenAI** | Your Microsoft contract, [with Microsoft's DPA](https://learn.microsoft.com/en-us/azure/foundry/responsible-ai/openai/data-privacy) | [Not without your permission](https://learn.microsoft.com/en-us/azure/foundry/responsible-ai/openai/data-privacy) | In the geography of your resource. Prompts that look like abuse can be stored for a review by people | The [deployment type](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/deployment-types) decides: any Azure region (Global), one zone (Data Zone; the EU zone can include Norway and Switzerland), or one geography (regional) |
| **Claude in Azure** | Microsoft's terms, and [Anthropic's Commercial Terms and DPA](https://platform.claude.com/docs/en/manage-claude/microsoft-foundry-data-handling) | Not by default, under the same Commercial Terms | Anthropic sets it [for each subscription](https://platform.claude.com/docs/en/manage-claude/microsoft-foundry-data-handling). Ask them | [Global, or only the US](https://platform.claude.com/docs/en/build-with-claude/claude-in-microsoft-foundry). There is no EU choice |
| **Claude on Amazon Bedrock** | Your AWS contract, with the [AWS DPA](https://aws.amazon.com/compliance/gdpr-center/) | [No](https://aws.amazon.com/bedrock/faqs/) | You [choose a mode](https://docs.aws.amazon.com/bedrock/latest/userguide/data-retention.html). Some models need storage | Global, or a profile such as [the EU](https://platform.claude.com/docs/en/build-with-claude/claude-in-amazon-bedrock#regions) |

"Not by default" has exceptions, for example when somebody sends feedback to the vendor or turns sharing on.

**OpenAI API:** for some customers, OpenAI [may use API content](https://help.openai.com/en/articles/5722486) to train the classifiers that detect abuse, **without asking first**. The page names customers without a contact in OpenAI's sales team and without changed storage rules ("modified retention"). A key that you buy yourself on the website can be in this group. OpenAI says that this is separate from the training of its models.

**ChatGPT Free, Plus and Pro:** OpenAI may use your content for training until you turn that off, and this includes the tasks of Codex. Turn off **Improve the model for everyone** in the data controls of ChatGPT before the first task. It counts only for new conversations.

### What works in this kit, and without a person

"Without a person" means that a timer or another agent starts the work.

| Provider | In this kit | Without a person |
| --- | --- | --- |
| **ChatGPT plan** | Codex in Paperclip. Not for Hermes | Plus, Pro, Business and Enterprise: [documented by OpenAI](https://learn.chatgpt.com/docs/auth/ci-cd-auth) for trusted private automation, one run at a time and no public repositories. OpenAI prefers an API key |
| **OpenAI API** | Hermes: the default. Paperclip: a key for one agent | Yes |
| **Claude plan** | Claude Code in Paperclip, off by default, for one person. Not for Hermes | No. Only runs that you start and watch: [Anthropic's answer is not clear](../adr/0003-hosting-options.md#paperclip) |
| **Anthropic API** | Hermes: since v0.11.0, offline tests only. Paperclip: a key for one agent | Yes |
| **Azure OpenAI** | Hermes: since v0.11.0, offline tests only. Paperclip: not tested | Yes |
| **Claude in Azure, Claude on Amazon Bedrock** | **Not supported.** Hermes has no setting for them, and nobody has tested them with Paperclip | Not in this kit |

For OpenAI and Anthropic, Hermes always uses `api.openai.com` and `api.anthropic.com` ([hermes-providers.py](../../hosting/paperclip-hermes/kit/container/hermes-providers.py)). So it cannot use the regional addresses of OpenAI. [Choose the provider of Hermes](../../hosting/paperclip-hermes/kit/README.md#choose-the-provider-of-hermes) says how to set one.

## The region of the server is not the region of the model

You choose the region of the server, the database and the backups in the install. The model runs where the provider's contract and settings say. A server in London can send its prompts to a model in the US.

- **Azure OpenAI from UK South:** most new models are only "Global" there, unless you pay for reserved capacity. Microsoft then may process a prompt in any Azure region. A resource in an EU region can use an EU Data Zone ([models by region](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure-region-availability)). It does not have to be in the region of the server.
- **An EU Data Zone is not only the EU.** Microsoft says that it [can include EFTA countries](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/deployment-types#data-zone-deployments) such as Norway and Switzerland, and that it can add regions without notice. Another [Microsoft page](https://learn.microsoft.com/en-us/azure/foundry/responsible-ai/openai/data-privacy) names only EU member states. If a rule or a contract says "only in the EU", use a regional deployment (Standard or Regional Provisioned) in an EU region: Azure then processes prompts in the geography of that region. Fewer models have this type, and new models get it last.
- **UK South is outside Microsoft's EU Data Boundary.** That covers [the EU and EFTA](https://learn.microsoft.com/en-us/privacy/eudb/eu-data-boundary-learn), and the UK is in neither.

## Backups and the deletion of data

- **45 days.** Azure has a rule to delete each backup 45 days after it was made ([storage.tf](../../hosting/paperclip-hermes/terraform/modules/trust/storage.tf)). **Nobody has checked that this works.** The files are protected against deletion for their first 30 days, and Microsoft's documentation [leaves open](https://learn.microsoft.com/en-us/azure/storage/blobs/lifecycle-management-overview#known-issues-and-limitations) if such a rule deletes them afterwards. If not, old data stays longer ([issue 248](https://github.com/agenticcodingops/software-factory/issues/248)). Do not promise 45 days to anybody before this is known.
- **A second region.** Azure copies each backup to the [paired region](https://learn.microsoft.com/en-us/azure/reliability/regions-list). The pair of UK South is UK West. For some regions, the pair is in another country: North Europe (Ireland) and West Europe (Netherlands) are a pair.
- **No early deletion after the pilot end date.** After `pilot_end_date`, a step of the operator [locks the protection](../../hosting/paperclip-hermes/terraform/README.md#pilot-closure-operator-at-pilot_end_date). From then on nobody can delete a backup in its first 30 days, also not you. So you cannot remove one person's data from the backups on request.
- **A restore must repeat a deletion.** A backup brings back everything that was there when it was made, also data that you deleted later. Keep a list of your deletions outside the server, without the deleted data, and repeat them after each restore.

The host encrypts a backup before it sends it. With the setting that the guide uses, only you hold the key that opens it ([A9](../operator/first-install.md#a9-create-the-backup-key-age-key)).

## Weak points to put in your risk assessment

- **Short container logs.** Each container keeps at most three files of 10 MB, on the server only ([compose.yaml](../../hosting/paperclip-hermes/kit/compose.yaml)). Old lines are lost, so do not count on them to find out what happened weeks ago.
- **No access log for storage or Key Vault.** The Terraform code turns none on. You cannot see later who read a backup or a secret. You can turn logs on yourself, for [storage](https://learn.microsoft.com/en-us/azure/storage/blobs/monitor-blob-storage) and for [Key Vault](https://learn.microsoft.com/en-us/azure/key-vault/general/logging).
- **One installation is for one group of people who trust each other.** Do not put two customers, or teams that must not see each other's data, on one installation.
- **Agents can read the AI logins.** The coding agents share the Paperclip container. There they can read its master key and the AI logins ([kit README](../../hosting/paperclip-hermes/kit/README.md#private-https-and-operator-sign-in)).
- **Text can mislead an agent.** An instruction hidden in a repository, an issue or a web page can make an agent send data or a login to somebody else. Give the agents only data and rights that you can afford to lose.

## The vendors

| Vendor | What it gets | Contract |
| --- | --- | --- |
| **Microsoft** | The server, its disks, the backups, the secrets in Key Vault, cost data and alert mails | [Microsoft DPA](https://aka.ms/DPA) |
| **GitHub** | Your instance repository, the repository that the agents work in, workflow logs and approvals | [GitHub DPA](https://github.com/customer-terms/github-data-protection-agreement) |
| **Tailscale** | Logins, names of devices, the access policy and [a log of connections](https://tailscale.com/docs/features/logging). The content is [encrypted from end to end](https://tailscale.com/docs/concepts/tailscale-encryption) | [Tailscale DPA](https://tailscale.com/dpa). A company needs a paid plan: the free one is for [non-commercial use](https://tailscale.com/pricing) |
| **Each AI provider that you connect** | The prompts of its agents, with the code and the files that they contain, and the answers | [See above](#compare-the-providers) |

If you connect more, for example a chat service or a tool for an agent, add its vendor to your list.

## What your company must do itself

1. **Contracts.** Agree a business contract, with a DPA, with each vendor in the list. Check the rules for a transfer to another country, such as the US.
2. **A record of processing.** Write down which personal data the agents use, why, where it is, who gets it and for how long.
3. **A risk assessment.** Start with the weak points above. Decide with your data protection officer or a lawyer if you need a formal impact assessment.
4. **Rules for people.** Say which data may go to an agent, who may write to it, and who deletes data on request and after a restore.

The reasons and more sources are in [ADR 0003](../adr/0003-hosting-options.md#company-data-and-gdpr).

**Next:** the [first install](../operator/first-install.md) · [All documentation](../README.md)
