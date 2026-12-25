# ADR 0003: Where to run the kit: hosting options

- **Status:** Proposed, 2026-12-25. The operator has not accepted it yet ([Open points](#open-points)).
- **Applies to:** `hosting/paperclip-hermes/`. It changes no code and no setting. [ADR 0001](0001-azure-deployment.md) stays the design of the Azure option.
- **Facts:** repository facts were read at commit `67f4e84b`. Product facts, terms and prices were read on 2026-12-25 and change often, so check them again before you rely on them. "Not confirmed" marks what nobody could prove or test. Nothing here is legal advice.
- **Notation:** "Operator" is the person accountable for a repository, as in ADR 0001. An "adopter" is anyone who installs this project. "The kit" is the [Docker Compose kit](../../hosting/paperclip-hermes/kit/README.md). The status words are those of the [README](../../README.md#status).
- **Numbering:** ADR 0001 also plans an ADR on the pilot security model. It is not written, and it takes the next free number after this one.

Every option here runs the agents in containers. So the choice is not "Docker or a virtual machine". The choice is **who creates and operates the machine that runs them**: this project (option A), you (option B), or a cloud provider's managed service (option C).

This ADR proposes to support A and B with the same kit, and not to build C now. Today no option is ready for production: A has never run on a real Azure subscription, and B has no complete guide and no test of its installer.

## Context

**What this project is for.** AI agents need a place to run, a way to give them work, and limits on what they can do. This project provides infrastructure to run, operate and govern agents in an environment that its owner controls. The owner decides who can reach it, which credentials the agents hold, which changes are approved, and where the data and the backups are stored. Azure is the only cloud with automation today. AWS may follow ([The cloud seam](#the-cloud-seam-and-a-later-aws-version)).

**Who does what.** [Paperclip](https://github.com/paperclipai/paperclip) is the control plane for agents. Budgets and approvals for a single agent are its features, not ours. This repository adds the layer below: a hardened host, private access, encrypted backups, upgrades with a rollback, and approvals for changes to the host.

**What it does not promise:**

- Not all data stays in your environment. Each AI provider that you connect receives the prompts of its agents.
- The kit is not a strong boundary for untrusted code. Only the tools of Hermes run in the separate SSH sandbox. Paperclip's own coding agents run inside the Paperclip container, and there they can read its master key and signing secrets ([sign-in, known limitation](../../hosting/paperclip-hermes/kit/README.md#private-https-and-operator-sign-in)). Treat the code in this pilot as trusted.
- The cost guard is not a spending cap, because cost data arrives late ([Limits](../site/limits.md#known-constraints-in-the-design)).

### "Docker or a VM" is not the question

The project began with Docker containers and later added an Azure VM. A common reason to ask for a VM is the belief that only a VM lets an agent use a Claude subscription, through the sign-in of the command-line tool, instead of paid API usage. The evidence does not support that belief:

- **The containers never went away.** On the VM, Paperclip, PostgreSQL, Hermes, Caddy and the sandbox all run in Docker containers ([compose.yaml](../../hosting/paperclip-hermes/kit/compose.yaml)).
- **The kit signs in inside a container.** The documented command is `docker compose exec -it -u 1000:1000 paperclip claude-subscription`. Its [checks](../../hosting/paperclip-hermes/kit/container/claude-subscription.sh) look at the container's variables, the tool version and the credential folder. None looks for a VM or for Azure. No live sign-in has been recorded yet.
- **Anthropic documents it.** "You can run Claude Code in any Docker or OCI container image" ([sandbox environments](https://code.claude.com/docs/en/sandbox-environments)). A container host can also be remote: "either on your machine or on a cloud host such as GitHub Codespaces" ([dev containers](https://code.claude.com/docs/en/devcontainer)).
- **OpenAI documents the same for Codex.** It describes sign-in on a "remote or headless environment" and copying the login file into a Docker container ([Codex authentication](https://learn.chatgpt.com/docs/auth)).

From this we conclude that the sign-in needs four things: the unmodified tool, a terminal for one login, storage that survives a restart, and one owner. A VM, a server at home and a rented server can all provide them. So the type of AI sign-in does not decide between A and B. Accounts, cost, automation and responsibility do.

## The hosting options

- **A. Azure VM, operated by this project.** Terraform creates one Ubuntu 24.04 VM in your Azure subscription. GitHub Actions workflows in your private repository deploy, back up, stop and remove it.
- **B. Your own machine, with only the kit.** You provide one dedicated Ubuntu 24.04 machine: a server at home, a rented server, or a VM in any cloud. You install and operate the kit by hand.
- **C. Managed container service.** A service such as Azure Container Apps runs the containers, and there is no machine to look after. This project has no code for it.

Option B does not mean "any Docker host that you already have". The kit takes over the machine: it moves the data folders of Docker, rewrites the Docker settings, adds firewall rules, sets the time zone of the machine and may stop Docker once. Other workloads on that machine can break ([Prepare the dedicated host](../../hosting/paperclip-hermes/kit/README.md#prepare-the-dedicated-host)). Docker Desktop on Windows or a Mac does not work, because the installer needs Ubuntu and systemd.

### Which one fits you

- **You need data that you cannot lose, or a service that must not stop:** none of these options is ready yet.
- **You have GitHub Enterprise and the Owner role in Azure, and you want approvals and a history of changes:** A, as a pilot.
- **You do not have GitHub Enterprise, or you want your own hardware, another cloud or longer running hours:** B. Wait for its guide, unless you know Linux, Docker and Tailscale well and accept the [gaps](#what-works-today-and-what-does-not).
- **You do not want to look after an operating system:** C would fit, but it does not exist here.
- **You want to use a Claude or ChatGPT subscription, or an API key:** this does not decide between A and B. Read [AI sign-in types](#ai-sign-in-types).

### A and B side by side

The table says what the code is made to do. The only runs on record are the CI tests of the kit in containers.

| | A. Azure VM, operated by this project | B. Your own machine, with only the kit |
| --- | --- | --- |
| **Status today** | Pilot: the code exists and is tested offline only | The kit is Implemented. A supported install on your own machine is Proposed: no complete guide, and CI does not run the installer |
| **Pros** | Approved deployments. Scheduled backups, stops and cost checks. No long-lived cloud secret stored in GitHub | Fewer accounts: no Azure or GitHub Enterprise, but still Tailscale and GitHub. Any provider or your own hardware. You decide when it runs |
| **Cons** | Many accounts. A long setup: we count about 10 pull requests and 6 approved runs in the guide. Azure only. Not a 24/7 service | You do everything by hand: upgrades, monitoring, backup access, cost control. No approvals and no history of changes |
| **What you need** | GitHub Enterprise, Azure Owner role, Entra Application Administrator role, Tailscale, a second GitHub account ([exact list](../operator/first-install.md#prerequisites)) | Ubuntu 24.04 on amd64, root access, a separate data disk mounted at `/data`, a firewall that denies inbound internet traffic, Tailscale |
| **What the agents need** | One GitHub repository to work in, and a token that a second GitHub account owns. An OpenAI API key for Hermes | The same |
| **Cost of the infrastructure** | About £50 a month at 8 hours a day, or £67 at 12 hours. Stopped: about £15. These are UK estimates from 2026-11-26. GitHub Enterprise is extra. See [Cost](#cost) | What your machine costs. This project adds no fee |
| **Running hours** | Stops every day: after 8 hours by default, and the longest setting is 14. A stop can be late. No schedule starts it again ([Limits](../site/limits.md#known-constraints-in-the-design)) | You decide |
| **Way in** | Tailscale only. The network rules deny inbound internet traffic | Tailscale only for the kit. You must close all other inbound access yourself |
| **Way out** | The agents have open outbound access. The host has its own network with no other machines | The agents have open outbound access. They may also reach devices on your home or office network, and in your Tailscale network if its policy allows it: the kit blocks only the cloud metadata addresses (not tested) |
| **Cloud identity** | None on the VM. The kit also blocks the metadata address for the containers. Both still need a live check | None from the kit. If your cloud gives the machine an identity, remove it. The kit also blocks the IPv4 metadata address |
| **Data on disk** | Azure disk encryption, with encryption at host switched on | Not encrypted by the kit. Encrypt the disk yourself: rollback copies on it are not encrypted |
| **Backups** | Before each planned stop, and at night if the host still runs. Encrypted, to Azure Blob in a separate vault. Workflows renew the short-lived upload access | The timer works only with Azure Blob and an access token of at most 7 days, which you renew by hand. An encrypted backup to a local folder exists only as a manual command |
| **Restore** | By hand, on the same host or on a newly installed one ([guide](../operator/restore.md)). The restore workflow is switched off. A host that it rebuilt, or a parked host, cannot return to service in this release ([Limits](../site/limits.md#what-it-does-not-do-yet)) | By hand, with the same commands |
| **Upgrades of the kit** | An approved workflow. A failed health check starts the rollback | The same kit command by hand, with the same rollback. You finish it with a second command |
| **Approvals and audit** | A person approves each deployment, and GitHub keeps the history | None. Whoever has root on the machine decides |

A and B share these limits today:

- Hermes works only with an OpenAI API key.
- Nobody has restored a backup on a real host.
- This project does not upgrade Ubuntu or Docker after the install. That is your task on both.

### Option C in short

- **Pros:** no operating system and no root access to a host to manage. The database can be a managed service.
- **Cons:** a new design. The scripts for backup, restore and upgrade must be rewritten, and some controls that the kit relies on are weaker or missing ([Alternatives](#alternatives-not-taken)).
- **Cost:** see below. The applications have schedulers and chat gateways, so they probably need to run all the time.

### Cost

There is no measured bill for any option. AI usage is a separate cost, and the kind of host does not change it. The list prices below were read on 2026-12-25.

- **A.** The amounts in the table are the [UK estimates of ADR 0001](0001-azure-deployment.md#cost-guardrails) from 2026-11-26, not bills. They cover the VM for both applications (4 vCPU, 16 GiB), its disks and its address. Add GitHub Enterprise: [$21 per user a month](https://github.com/pricing), with a 30-day trial. Whether the second GitHub account needs a paid seat too depends on the organization that owns the agents' repository.
- **B.** A machine of the same size in a cloud is not free either. We expect B to save money mainly when you already own the hardware or do not need GitHub Enterprise.
- **A and B.** Companies need a paid Tailscale plan, because the free one is for "non-commercial use" ([Tailscale pricing](https://tailscale.com/pricing)).
- **C.** Our calculation from the [list prices](https://azure.microsoft.com/en-gb/pricing/details/container-apps/) of Azure Container Apps in UK South, for compute only, without storage, database or network. We used 730 hours a month, took off the free monthly amount of the Consumption plan, and included the management fee of the Dedicated plan:

| Running time | C: 4 vCPU, 8 GiB, Consumption plan | C: 4 vCPU, 16 GiB, Dedicated plan | A: 4 vCPU, 16 GiB, with disks and address |
| --- | --- | --- | --- |
| All the time | About $434 when always active, $124 when always idle | About $387 | About £119, but A cannot run all the time today |
| 8 hours a day | About $140 when always active | Not calculated | About £50 |

The amounts for C are in US dollars and those for A in pounds, as the sources give them, so compare them only roughly. The £119 is our calculation from the same estimates: 730 hours at about £0.142, plus about £15 for the disks and the address.

The real use of the applications has not been measured, so the true value for C on the Consumption plan is not known.

This ADR does not say that a subscription is cheaper than API usage. Nobody has compared them for a known workload.

## What works today, and what does not

**Option A.** All parts have code, from the first setup to the daily operation, and offline tests. Nothing has run on a real subscription. [Limits](../site/limits.md) lists what is switched off. "Any Azure subscription" is the goal, but these conditions apply today:

- The approval step needs GitHub Enterprise. On smaller plans, "required reviewers are only available for public repositories" ([GitHub](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)), and the settings repository is private.
- The operator needs the role named Owner on each subscription. A combination of smaller roles is refused.
- A new subscription has no cost data at first. Microsoft says that it "might take up to 48 hours" ([Cost Management data](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/understand-cost-mgt-data)). A forecast can take longer: one week after the first charges ([error codes](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/cost-management-error-codes)). Until then the cost checks can refuse to continue.
- Subscription types without Cost Management support cannot pass the cost checks. That page lists Azure for Students, Azure Sponsorship and classic Cloud Solution Provider subscriptions among them. The setup step `trust` then ends with an error at its last check, and no option skips that check. `ph-deploy` has the input `override_cost`, but the scheduled cost checks keep failing.
- `monthly_credit` is a required number, and it is compared with the forecast for the whole subscription. Other costs in the same subscription can therefore stop the host.
- Only the public Azure cloud works. The addresses of the US Government and China clouds are not configurable.
- The Tailscale policy of the whole network is managed by the instance repository. If you already use Tailscale, consider a separate network for the agents.

**Option B.** The containers, a backup, a restore and an upgrade with its rollback are tested in CI on Ubuntu 24.04, without any cloud. That test covers Paperclip, PostgreSQL and Caddy. Hermes and its sandbox have unit tests only. These gaps stand between that and a supported install:

1. No page leads from the download to a running system. The kit README has the single steps, but it sends readers to the Azure workflows.
2. The numbered steps join Tailscale before the step that creates the key for the join command.
3. `sfctl configure-install`, which writes all first settings, accepts only an Azure VM as the host.
4. The installer does not create `/opt/software-factory/current`, but the nightly backup uses that path.
5. No scheduled backup works without an Azure storage account.
6. The kit archive of a release cannot be upgraded later. A Git checkout of the release can.
7. No CI job runs the whole installer, `bootstrap.sh`. This gap concerns option A too.
8. The kit does not create the `admin` user that the documented Tailscale SSH commands expect.
9. Without a configuration file, the installer sets the time zone of the machine to UTC and does not ask.
10. Nobody has tested whether the containers can reach the local network of the machine.

**Not tested on any option:** arm64 machines, Windows Subsystem for Linux as a host, AWS and Google Cloud. On Google Cloud, the metadata rule may break name lookup in the containers. That is not confirmed.

## AI sign-in types

A and B run the same containers, so this table is the same for both. Option C is not built. A sign-in there looks possible, because Azure Container Apps has a [console](https://learn.microsoft.com/en-us/azure/container-apps/container-console) for a running container, but nobody has tested it.

"Yes" in the last column means that the kit documents it and has the code for it. No sign-in of any kind has been recorded on a real host.

| Sign-in | What the vendor documents | What the kit supports today (A and B) |
| --- | --- | --- |
| **Claude subscription, interactive login** | Allowed for the owner's own use in the unmodified tool ([legal page](https://code.claude.com/docs/en/legal-and-compliance)). Accounts cannot be shared ([Consumer Terms](https://www.anthropic.com/legal/consumer-terms)) | Yes, opt-in, for one human user who starts and watches each run. The login file stays on its own Docker volume, which no backup includes |
| **Claude subscription, one-year token** | Documented for "CI pipelines, scripts, or other environments where interactive browser login isn't available" ([authentication](https://code.claude.com/docs/en/authentication)) | Possible, but not the default. The token is then stored in the database, in every backup and in every rollback copy |
| **Claude API key** | The "preferred way" for third-party tools ([support article](https://support.claude.com/en/articles/13189465-log-in-to-your-claude-account)) | Yes, stored as a secret of one agent. It is in the database and the backups. A key for the whole server is refused |
| **Claude through a cloud provider** (Microsoft Foundry, Amazon Bedrock, Google Cloud) | Supported by Claude Code ([authentication](https://code.claude.com/docs/en/authentication)) | Not documented and not tested in this kit |
| **Codex with a ChatGPT plan** | Documented for remote machines and containers. "The right way to authenticate automation is with an API key" ([Codex in CI](https://learn.chatgpt.com/docs/auth/ci-cd-auth)). Accounts cannot be shared ([terms](https://openai.com/policies/row-terms-of-use/)) | Yes, through Paperclip's OpenAI connector. This login is probably in the database and the backups. We found no statement from OpenAI about Paperclip |
| **OpenAI API key for Hermes** | Normal API use | Yes, and it is the only choice for Hermes. The kit refuses every other provider, including Azure OpenAI |

How to choose:

- **One person who starts and watches the runs:** your own subscription is technically possible, on A and on B. Read the warnings below first.
- **A team, shared access, schedules or agents that work alone:** use an API key with a spend limit.

Warnings about subscriptions. They are the same for A and B:

- **Unattended use.** The [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) forbid access "through automated or non-human means", except with an API key or where Anthropic explicitly permits it. Anthropic documents unattended runs through its own features, such as [scheduled tasks](https://code.claude.com/docs/en/routines). We found no statement for the case that another program, such as Paperclip, starts Claude Code without a person. So this project decided not to allow it, and the kit refuses most automatic starts. It cannot prove who started a run ([Billing path per agent](../../hosting/paperclip-hermes/kit/README.md#billing-path-per-agent)).
- **The included usage is not guaranteed.** Anthropic reserves the right to charge third-party tools to usage credits "rather than subscription limits". It also prohibits tools that "attempt to route third-party traffic against subscription limits", and says that it may act against such use ([support article](https://support.claude.com/en/articles/13189465-log-in-to-your-claude-account)). Whether Paperclip counts as such a tool is not confirmed. So the risk is more than a higher bill.
- **An API key can also use plan money.** Anthropic's Max, Ultra and Team plans offer a [monthly API credit](https://support.claude.com/en/articles/17154008-monthly-api-credits-for-max-ultra-and-team-plans). Whether it covers runs that Paperclip starts is not confirmed.
- **A planned change can stop these runs.** Paperclip starts Claude Code in its print mode. Anthropic plans a new default for that mode, which [does not use the subscription login](https://code.claude.com/docs/en/headless). No date is given. The kit pins the version, so the change arrives only with an update.
- **Check the terms for your country and your use.** The UK version of the Consumer Terms describes a consumer as a person who acts "wholly or mainly outside" a trade or business. If you run the agents for your business, check this first.
- **Hosting for other people is different.** To run Claude Code in a service for others, you must accept Anthropic's Commercial Terms and follow the conditions on its [legal page](https://code.claude.com/docs/en/legal-and-compliance). For example, each user must sign in with their own account or key, and you may not resell the usage.

## Decision proposed

1. **One kit for all.** The Compose kit is the common product. A and B run the same files, images and commands. A difference between them is a setting, not a second kit.
2. **Support two ways: A and B.** A is for people who want approvals and automation on Azure. B is for people who bring their own machine.
3. **B is called supported only when all of these are true:**
   - one page leads from the download to sign-in, a backup, a restore and an upgrade;
   - the gaps 2, 3, 4, 8 and 9 of the list above are gone, and the page tells the reader to install from a Git checkout because of gap 6;
   - a test shows whether the containers can reach the local network (gap 10), and the page says how to prevent it;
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
- **First start.** "User data is limited to 16 KB" on EC2 ([AWS](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/instancedata-data-retrieval.html)). The first-start file of this project is about 29 KB, and about 15 KB when it is compressed, which leaves little room.
- **Sign-in from GitHub.** The Azure trust accepts only approved workflow files. AWS lists a [matching condition](https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_iam-condition-keys.html), but [GitHub's page](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws) says that custom claims are not available in AWS. It needs a live test.

## Alternatives not taken

- **Offer "Docker" and "VM" as two products.** Both would run the same containers. Two products would double the work and hide the real choice.
- **Support only A.** It leaves out everyone without GitHub Enterprise or Azure.
- **Support only B.** It would drop the approvals, the scheduled stops and the cost checks, which are the governance part of the project.
- **Azure Container Apps now.** It is the closest fit for "no machine to look after", but it is a redesign. It "doesn't allow privileged containers mode", and its settings have no place for the capability limits that the kit uses ([containers](https://learn.microsoft.com/en-us/azure/container-apps/containers)). Lasting storage is Azure Files only. PostgreSQL and the agents' folders need real file permissions, so only its NFS form fits, and the service "doesn't support encryption in transit for NFS file shares" ([storage](https://learn.microsoft.com/en-us/azure/container-apps/storage-mounts)). During an update, the old version runs until the new one is ready ([revisions](https://learn.microsoft.com/en-us/azure/container-apps/revisions)), but two Hermes gateways must never share one data folder ([Hermes](https://github.com/NousResearch/hermes-agent/blob/v0.23.4/website/docs/user-guide/docker.md)). The scripts for backup, restore and upgrade expect root on a Docker host.
- **Azure Container Instances.** File shares are "limited to CIFS support" ([volumes](https://learn.microsoft.com/en-us/azure/container-instances/container-instances-volume-azure-files)). PostgreSQL cannot set the [file permissions](https://learn.microsoft.com/en-us/troubleshoot/azure/azure-kubernetes/storage/could-not-change-permissions-azure-files) that it needs there.
- **Azure App Service.** Its extra containers "share the same network namespace" as the main application ([sidecars](https://learn.microsoft.com/en-us/azure/app-service/configure-sidecar)), so the separate sandbox network would be lost.
- **Azure Kubernetes Service.** It can express most of the kit's controls. But it still runs VMs: a production system pool "must contain at least two nodes" of at least 4 vCPU each ([system pools](https://learn.microsoft.com/en-us/azure/aks/use-system-pools)). It fits organizations that already run Kubernetes.
- **Azure Container Apps Sandboxes for the agents' tools.** Each sandbox is "an isolated microVM" ([overview](https://learn.microsoft.com/en-us/azure/container-apps/sandboxes-overview)), which is a stronger boundary than a container on the same host. It could later replace the SSH sandbox of Hermes, not the whole host. Hermes has no ready connection to it at the pinned version, and nobody here has tested it.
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
5. May the budget webhook of A become optional? It is the only part that needs the Entra Application Administrator role. Proposed: yes, and on by default. Without it, a stop because of cost depends on GitHub Actions alone.

Still to find out:

- Does the whole installer work on a real machine, on Azure or elsewhere?
- Does the Claude sign-in work and survive a restart on a real host?
- Can containers reach the local network of a home server? The firewall rules suggest that they can.
- How does Anthropic treat Claude Code runs that Paperclip starts? Do its conditions for products that contain Claude Code apply to a public kit that starts Paperclip's image? Only Anthropic can answer.
- Should the project automate the updates of Ubuntu and Docker, and which part?
