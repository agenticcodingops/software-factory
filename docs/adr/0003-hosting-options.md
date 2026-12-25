# ADR 0003: Where to run the kit: hosting options

- **Status:** Proposed, 2026-12-25. The operator has not accepted it yet ([Open points](#open-points)).
- **Applies to:** `hosting/paperclip-hermes/`. It changes no code and no setting. [ADR 0001](0001-azure-deployment.md) stays the design of the Azure option.
- **Facts:** repository facts were read at commit `67f4e84b`. Product facts, terms and prices were read on 2026-12-25 and change often, so check them again before you rely on them. "Not confirmed" marks what nobody could prove or test. Nothing here is legal advice.
- **Notation:** "Operator" is the person accountable for a repository, as in ADR 0001. An "adopter" is anyone who installs this project. "The kit" is the [Docker Compose kit](../../hosting/paperclip-hermes/kit/README.md). The status words are those of the [README](../../README.md#status).
- **Numbering:** ADR 0001 also plans an ADR on the pilot security model. It is not written, and it takes the next free number.

Every option here runs the agents in Docker containers. So the choice is not "Docker or a virtual machine". The choice is **who creates and operates the machine that runs Docker**: this project (option A), you (option B), or a managed container service (option C).

This ADR proposes to support A and B with the same kit, and not to build C now. Today no option is ready for production: A has never run on a real Azure subscription, and B has no complete guide and no test of its installer.

## Context

**What this project is for.** AI agents need a place to run, a way to give them work, and limits on what they can do. This project provides infrastructure to run, operate and govern agents in an environment that its owner controls. The owner decides who can reach it, which credentials the agents hold, which changes are approved, and where the data and the backups are stored. Azure is the only cloud with automation today. AWS may follow ([The cloud seam](#the-cloud-seam-and-a-later-aws-version)).

**Who does what.** [Paperclip](https://github.com/paperclipai/paperclip) is the control plane for agents. Budgets and approvals for a single agent are its features, not ours. This repository adds the layer below: a hardened host, private access, encrypted backups, upgrades with a rollback, and approvals for changes to the host.

**What it does not promise:**

- Not all data stays in your environment. Each AI provider that you connect receives the prompts of its agents.
- The kit is not a strong boundary for untrusted code. Only the tools of Hermes run in the separate SSH sandbox. Paperclip's own coding agents run inside the Paperclip container ([sign-in, known limitation](../../hosting/paperclip-hermes/kit/README.md#private-https-and-operator-sign-in)). Treat the code in this pilot as trusted.
- The cost guard is not a spending cap, because cost data arrives late ([Limits](../site/limits.md#known-constraints-in-the-design)).

### "Docker or a VM" is not the question

The project began with Docker containers and later added an Azure VM. A common reason to ask for a VM is the belief that only a VM lets an agent use a Claude subscription, through the sign-in of the command-line tool, instead of paid API usage. The evidence does not support that belief:

- **The containers never went away.** On the VM, Paperclip, PostgreSQL, Hermes, Caddy and the sandbox all run in Docker containers ([compose.yaml](../../hosting/paperclip-hermes/kit/compose.yaml)).
- **The kit signs in inside a container.** The documented command is `docker compose exec -it -u 1000:1000 paperclip claude-subscription`. Its [checks](../../hosting/paperclip-hermes/kit/container/claude-subscription.sh) look at the container's variables, the tool version and the credential folder. None looks for a VM or for Azure. No live sign-in has been recorded yet.
- **Anthropic documents it.** "You can run Claude Code in any Docker or OCI container image" ([sandbox environments](https://code.claude.com/docs/en/sandbox-environments)). A container host can also be remote: "either on your machine or on a cloud host such as GitHub Codespaces" ([dev containers](https://code.claude.com/docs/en/devcontainer)).
- **OpenAI documents the same for Codex.** It describes sign-in on a "remote or headless environment" and copying the login file into a Docker container ([Codex authentication](https://learn.chatgpt.com/docs/auth)).

The sign-in needs four things: the unmodified tool, a terminal for one login, storage that survives a restart, and one owner. A VM, a server at home and a rented server can all provide them. So the type of AI sign-in does not decide between A and B. Accounts, cost, automation and responsibility do.

## The hosting options

- **A. Azure VM, operated by this project.** Terraform creates one Ubuntu 24.04 VM in your Azure subscription. GitHub Actions workflows in your private repository deploy, back up, stop and remove it.
- **B. Your own machine, with only the kit.** You provide one dedicated Ubuntu 24.04 machine: a server at home, a rented server, or a VM in any cloud. You install and operate the kit by hand.
- **C. Managed container service.** A service such as Azure Container Apps runs the containers, and there is no machine to look after. This project has no code for it.

Option B does not mean "any Docker host that you already have". The kit takes over the machine: it moves the data folders of Docker, rewrites the Docker settings, adds firewall rules and may stop Docker once. Other workloads on that machine can break ([Prepare the dedicated host](../../hosting/paperclip-hermes/kit/README.md#prepare-the-dedicated-host)). Docker Desktop on Windows or a Mac does not work, because the installer needs Ubuntu and systemd.

| | A. Azure VM, operated by this project | B. Your own machine, with only the kit | C. Managed container service |
| --- | --- | --- | --- |
| **Status today** | Pilot: the code exists and is tested offline only | The kit is Implemented. A supported install on your own machine is Proposed: no complete guide, and CI does not run the installer | Not started |
| **Good for** | Teams and people who want approvals, automation and an audit trail on Azure | People without GitHub Enterprise or Azure, or who want to choose the machine and its hours | Later, for people who want no operating system to look after |
| **Pros** | Approved deployments. Scheduled backups, stops and cost checks. No long-lived cloud secret stored in GitHub | Fewest accounts. Any provider or your own hardware. You decide when it runs | No operating system or host root access to manage. The database can be a managed service |
| **Cons** | Many accounts and a long setup. Azure only. Not a 24/7 service | You do everything by hand: updates, monitoring, backup access, cost control | A new design and a rewrite of the operating scripts. Weaker or missing controls that the kit relies on |
| **What you need** | GitHub Enterprise, Azure Owner role, Entra Application Administrator role, Tailscale, a second GitHub account ([exact list](../operator/first-install.md#prerequisites)) | Ubuntu 24.04 on amd64, root access, a separate data disk mounted at `/data`, a firewall that denies inbound internet traffic, Tailscale, a second GitHub account for the agents' token | Not designed |
| **Cost of the infrastructure** | About £50 a month at 8 hours a day, or £67 at 12 hours. Stopped: about £15. These are the [UK estimates of ADR 0001](0001-azure-deployment.md#cost-guardrails), not bills. GitHub Enterprise is extra | What your machine costs. This project adds no fee | Compute alone: about $124 to $434 a month for a smaller size, see [below](#cost) |
| **Running hours** | Stops every day: after 8 hours by default, and the longest setting is 14. A stop can be late. No schedule starts it again ([Limits](../site/limits.md#known-constraints-in-the-design)) | You decide | Probably all the time, because schedulers and chat gateways need it |
| **Way in** | Tailscale only. The network rules deny inbound internet traffic | Tailscale only for the kit. You must close all other inbound access yourself | Not designed |
| **Way out** | The agents have open outbound access. The host has its own network with no other machines | The agents have open outbound access. On a home or office network they may also reach local devices: the kit blocks only the cloud metadata addresses (not tested) | Not designed |
| **Cloud identity** | None on the VM. The kit also blocks the metadata address for the containers. Both still need a live check | None from the kit. If your cloud gives the machine an identity, remove it. The kit also blocks the IPv4 metadata address | Would need a setting that hides the identity from the containers |
| **Data on disk** | Azure disk encryption, with encryption at host switched on | Not encrypted by the kit. Encrypt the disk yourself: rollback copies on it are not encrypted | Azure Files is the only lasting storage in Container Apps |
| **Backups** | Every night while the host runs, encrypted, to Azure Blob in a separate vault. Workflows renew the short-lived upload access | The timer works only with Azure Blob and an access token of at most 7 days, which you renew by hand. A local encrypted backup exists only as a manual command | Would have to be rewritten |
| **Restore** | By hand. The restore workflow is switched off | By hand, with the same commands | Would have to be rewritten |
| **Upgrades** | An approved workflow. A failed health check starts the rollback | The same kit command by hand, with the same rollback. You finish it with a second command | Would have to be rewritten |
| **Approvals and audit** | A person approves each deployment, and GitHub keeps the history | None. Whoever has root on the machine decides | Not designed |
| **AI sign-in** | See [AI sign-in types](#ai-sign-in-types) | The same as A | Not built |

Both A and B share three limits today. Hermes works only with an OpenAI API key. Nobody has restored a backup on a real host. Ubuntu itself is not patched by any workflow of this project.

### Cost

There is no measured bill for any option. AI usage is a separate cost, and it is the same for every option.

- **A.** Add the price of GitHub Enterprise ([$21 per user a month](https://github.com/pricing), with a 30-day trial). Companies also need a paid Tailscale plan, because the free one is for "non-commercial use" ([Tailscale pricing](https://tailscale.com/pricing)). The plan matters for B too.
- **C.** For Azure Container Apps in UK South, 4 vCPU and 8 GiB cost about $434 a month when they are active all the time, and about $124 when they are idle all the time ([list prices](https://azure.microsoft.com/en-gb/pricing/details/container-apps/), our calculation). That covers compute only, with half the memory of the default VM for both applications. The estimate for that VM, if it ran all the time, is about £119 with its disks and address. The real use of the applications has not been measured.

This ADR does not say that a subscription is cheaper than API usage. Nobody has compared them for a known workload.

## What works today, and what does not

**Option A.** All parts have code, from the first setup to the daily operation, and offline tests. Nothing has run on a real subscription. [Limits](../site/limits.md) lists what is switched off. "Any Azure subscription" is the goal, but these conditions apply today:

- The approval step needs GitHub Enterprise. On smaller plans, "required reviewers are only available for public repositories" ([GitHub](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)), and the settings repository is private.
- The operator needs the role named Owner on each subscription. A combination of smaller roles is refused.
- A new subscription has no cost data at first. Microsoft says that it "might take up to 48 hours" ([Cost Management data](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/understand-cost-mgt-data)). Until then the cost checks can refuse to continue.
- Subscription types without Cost Management support cannot pass the cost checks. That page lists Azure for Students, Azure Sponsorship and classic Cloud Solution Provider subscriptions among them. `ph-deploy` has the input `override_cost` for this, but the scheduled cost checks keep failing.
- `monthly_credit` is a required number, and it is compared with the forecast for the whole subscription. Other costs in the same subscription can therefore stop the host.
- Only the public Azure cloud works. The addresses of the US Government and China clouds are not configurable.
- The Tailscale policy of the whole network is managed by the instance repository. If you already use Tailscale, consider a separate network for the agents.

**Option B.** The containers, a restore and an upgrade with its rollback are tested in CI on Ubuntu 24.04, without any cloud. That test covers Paperclip, PostgreSQL and Caddy. Hermes and its sandbox have unit tests only. These gaps stand between that and a supported install:

1. No page leads from the download to a running system. The kit README has the single steps, but it sends readers to the Azure workflows.
2. The numbered steps join Tailscale before the step that creates the key for the join command.
3. `sfctl configure-install`, which writes all first settings, accepts only an Azure VM as the host.
4. The installer does not create `/opt/software-factory/current`, but the nightly backup uses that path.
5. No scheduled backup works without an Azure storage account.
6. The kit archive of a release cannot be upgraded later. A Git checkout of the release can.
7. No CI job runs the whole installer, `bootstrap.sh`. This gap concerns option A too.
8. The kit does not create the `admin` user that the documented Tailscale SSH commands expect.

**Not tested on any option:** arm64 machines, Windows Subsystem for Linux as a host, AWS and Google Cloud. On Google Cloud, the metadata rule may break name lookup in the containers. That is not confirmed.

## AI sign-in types

A and B run the same containers, so this table is the same for both. Option C is not built. A sign-in there looks possible, because these services offer an interactive shell, but nobody has tested it.

| Sign-in | What the vendor documents | What the kit supports today (A and B) |
| --- | --- | --- |
| **Claude subscription, interactive login** | Allowed for the owner's own use in the unmodified tool ([legal page](https://code.claude.com/docs/en/legal-and-compliance)). Accounts cannot be shared ([Consumer Terms](https://www.anthropic.com/legal/consumer-terms)) | Yes, opt-in, for one human user who starts and watches each run. The login stays on its own Docker volume and is never backed up |
| **Claude subscription, one-year token** | Documented for "CI pipelines, scripts, or other environments where interactive browser login isn't available" ([authentication](https://code.claude.com/docs/en/authentication)) | Possible, but not the default. The token is then stored in the database, in every backup and in every rollback copy |
| **Claude API key** | The "preferred way" for third-party tools ([support article](https://support.claude.com/en/articles/13189465-log-in-to-your-claude-account)) | Yes, stored as a secret of one agent. It is in the database and the backups. A key for the whole server is refused |
| **Claude through a cloud provider** (Microsoft Foundry, Amazon Bedrock, Google Cloud) | Supported by Claude Code ([authentication](https://code.claude.com/docs/en/authentication)) | Not documented and not tested in this kit |
| **Codex with a ChatGPT plan** | Documented for remote machines and containers. "The right way to authenticate automation is with an API key" ([Codex in CI](https://learn.chatgpt.com/docs/auth/ci-cd-auth)). Accounts cannot be shared ([terms](https://openai.com/policies/row-terms-of-use/)) | Yes, through Paperclip's OpenAI connector. This login is probably in the database and the backups. OpenAI says nothing about Paperclip that we could find |
| **OpenAI API key for Hermes** | Normal API use | Yes, and it is the only choice for Hermes. The kit refuses every other provider, including Azure OpenAI |

How to choose:

- **One person who starts and watches the runs:** an own subscription is possible, on A and on B.
- **A team, shared access, schedules or agents that work alone:** use an API key with a spend limit.

Five warnings about subscriptions:

- **Unattended use is a decision of this project, not a quoted ban.** Anthropic documents unattended runs through its own features, such as [scheduled tasks](https://code.claude.com/docs/en/routines). We found no statement for the case that another program, such as Paperclip, starts Claude Code without a person. So the kit refuses most automatic starts. It cannot prove who started a run ([Billing path per agent](../../hosting/paperclip-hermes/kit/README.md#billing-path-per-agent)).
- **The included usage is not guaranteed.** Anthropic reserves the right to charge third-party tools to usage credits "rather than subscription limits" ([support article](https://support.claude.com/en/articles/13189465-log-in-to-your-claude-account)). Whether Paperclip counts as such a tool is not confirmed.
- **A planned change can stop these runs.** Paperclip starts Claude Code in its print mode. Anthropic plans a new default for that mode, which [does not use the subscription login](https://code.claude.com/docs/en/headless). No date is given. The kit pins the version, so the change arrives only with an update.
- **Check the terms for your country and your use.** The UK version of the Consumer Terms describes a consumer as a person who acts mainly outside a trade or business.
- **Hosting for other people is different.** To run Claude Code in a service for others, you must accept Anthropic's Commercial Terms and follow the conditions on its [legal page](https://code.claude.com/docs/en/legal-and-compliance).

## Decision proposed

1. **One kit for all.** The Compose kit is the common product. A and B run the same files, images and commands. A difference between them is a setting, not a second kit.
2. **Support two ways: A and B.** A is for people who want approvals and automation on Azure. B is for people who bring their own machine.
3. **B is called supported only when all of these are true:**
   - one page leads from the download to sign-in, a backup, a restore and an upgrade;
   - the gaps 2, 3, 4 and 8 of the list above are gone;
   - a scheduled backup works without Azure, or the page says clearly that there is none;
   - a CI job runs `bootstrap.sh` on a clean Ubuntu 24.04 machine;
   - one install on a real machine is recorded.
4. **Do not build C now.** Look at it again when users ask for a host without an operating system and accept API keys as the first sign-in.
5. **Choose the AI sign-in by use, not by host.** The public pages do not present a subscription as a reason for a VM.
6. **Adopters configure, they do not fork.** Names, regions, sizes, limits and accounts are settings. No personal value belongs in the public repository. Where a limit is fixed in code, the documentation says so.
7. **Azure is the only cloud with automation.** Another cloud is option B until the conditions in the next section are met.

## The cloud seam and a later AWS version

The line between "any machine" and "Azure" already runs mostly between the kit and the code that operates it:

| Part | Tied to Azure? |
| --- | --- |
| Kit | Almost not. Azure appears in four files: the upload format of the backup, the check of the VM ID, two extra firewall rules, and the example backup settings |
| Tailscale module, merge gate, release and Renovate settings | No. Only the Terraform state of the Tailscale stack is stored in Azure |
| Workflow files `ph-*` | No Azure terms. They call one Python program |
| Python tools behind the workflows, operator bootstrap | Mixed. Azure calls and Azure IDs appear in many modules |
| Terraform `trust`, `host` and `guardrails` | Yes, completely |

**Proposed now:** describe this line, and keep new Azure calls in the two Azure helper modules (`azure.py` and `runcmd.py`). Add one optional `provider` setting for a target that accepts only `azure`. An unknown key is ignored today, so the code must refuse any other value.

**Not proposed now:** a general cloud interface, shared VM or storage modules, or an empty AWS option. HashiCorp says that Terraform "intentionally does not attempt to abstract over similar services offered by different vendors" ([module composition](https://developer.hashicorp.com/terraform/language/modules/develop/composition)). A shared interface should come from two working versions, not from a guess.

**Until then, option B is the way to AWS:** an EC2 machine with Ubuntu 24.04. Nobody has tested it.

A full AWS version would need its own stacks and tools beside the Azure ones. Most services have a counterpart, but four points change the design:

- **Backup upload.** The host now holds a write-only token for one storage container, for up to 7 days. An S3 presigned URL that a role session signs "expires when the role session expires" ([AWS](https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-presigned-url.html)).
- **Commands on the host.** AWS Systems Manager needs permission to act on the machine ([AWS](https://docs.aws.amazon.com/systems-manager/latest/userguide/setup-instance-permissions.html)). This design gives the machine no cloud identity.
- **First start.** "User data is limited to 16 KB" on EC2 ([AWS](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/instancedata-data-retrieval.html)). The first-start file of this project is about 29 KB.
- **Sign-in from GitHub.** The Azure trust accepts only approved workflow files. AWS lists a [matching condition](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_iam-condition-keys.html), but [GitHub's page](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws) says that custom claims are not available in AWS. It needs a live test.

## Alternatives not taken

- **Offer "Docker" and "VM" as two products.** Both would run the same containers. Two products would double the work and hide the real choice.
- **Support only A.** It leaves out everyone without GitHub Enterprise or Azure.
- **Support only B.** It would drop the approvals, the scheduled stops and the cost checks, which are the governance part of the project.
- **Azure Container Apps now.** It is the closest fit for "no machine to look after", but it is a redesign. It "doesn't allow privileged containers mode", and its settings have no place for the capability limits that the kit uses ([containers](https://learn.microsoft.com/en-us/azure/container-apps/containers)). Lasting storage is Azure Files only, and it "doesn't support encryption in transit for NFS file shares" ([storage](https://learn.microsoft.com/en-us/azure/container-apps/storage-mounts)). During an update, the old version runs until the new one is ready ([revisions](https://learn.microsoft.com/en-us/azure/container-apps/revisions)), but two Hermes gateways must never share one data folder ([Hermes](https://github.com/NousResearch/hermes-agent/blob/v0.23.4/website/docs/user-guide/docker.md)). The scripts for backup, restore and upgrade expect root on a Docker host.
- **Azure Container Instances.** File shares are "limited to CIFS support" ([volumes](https://learn.microsoft.com/en-us/azure/container-instances/container-instances-volume-azure-files)). PostgreSQL cannot set the [file permissions](https://learn.microsoft.com/en-us/troubleshoot/azure/azure-kubernetes/storage/could-not-change-permissions-azure-files) that it needs there.
- **Azure App Service.** Its extra containers "share the same network namespace" as the main application ([sidecars](https://learn.microsoft.com/en-us/azure/app-service/configure-sidecar)), so the separate sandbox network would be lost.
- **Azure Kubernetes Service.** It can express most of the kit's controls. But it still runs VMs: a production system pool "must contain at least two nodes" of at least 4 vCPU each ([system pools](https://learn.microsoft.com/en-us/azure/aks/use-system-pools)). It fits organizations that already run Kubernetes.
- **Weaker approvals for smaller GitHub plans.** This would make A easier to try, but approval before deployment is a main control of ADR 0001. Option B serves these users instead.

## Consequences

- The README shows the options and their status in one table. Neither way is ready for production.
- People without GitHub Enterprise or Azure get a planned way to use the project.
- The kit must stay independent of Azure. Each change to it has to work for A and for B, so CI needs a test of the installer without a cloud.
- Option B moves work and risk to its owner: updates, disk encryption, network separation, backup copies and monitoring. The guide has to say so at the start.
- There is no promise for AWS or for a managed container service.
- None of this changes release v0.10.0. The work starts after it.

## Open points

The operator decides:

1. Accept this ADR, with A and B as the two supported ways?
2. Which backup without Azure comes first for B: an encrypted copy in a local folder, or an upload to S3 storage? Proposed: the local folder. The code for the manual command exists. The guide must say that a copy on the same machine is lost with the machine.
3. Does Tailscale stay required for B? Proposed: yes, for the first version. The kit accepts only Tailscale names today.
4. Which provider comes next for Hermes? Proposed: a short reviewed list that starts with Azure OpenAI and an Anthropic API key. Subscriptions stay excluded.

Still to find out:

- Does the whole installer work on a real machine, on Azure or elsewhere?
- Does the Claude sign-in work and survive a restart on a real host?
- Can containers reach the local network of a home server? The firewall rules suggest that they can.
- How does Anthropic treat Claude Code runs that Paperclip starts? Only Anthropic can answer.
- Should the project automate the updates of Ubuntu, and which part?
