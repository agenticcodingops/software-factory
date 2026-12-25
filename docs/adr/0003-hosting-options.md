# ADR 0003: Where to run the kit, and how to pay for the AI

- **Status:** Accepted, 2026-12-25, but only for the list [Decided](#decided). Everything in [Proposed](#proposed) is a recommendation and is not accepted yet.
- **Applies to:** `hosting/paperclip-hermes/`. It changes no code and no setting. [ADR 0001](0001-azure-deployment.md) stays the design of the Azure option. Release v0.10.0 contains option A only, and this ADR adds nothing to it.
- **Facts:** terms, plans, prices and product facts were read on 2026-12-25 and change often. Check them again before you rely on them. This is not legal advice.
- **Words:** the "operator" is the person accountable for a repository. "The kit" is the [Docker Compose kit](../../hosting/paperclip-hermes/kit/README.md). "Plan" means a ChatGPT or Claude subscription. "Unclear" means that we found no statement from the vendor.

## Recommendation

**Host on one small Azure VM that stops every day (option A). Do not build a version for managed containers (option C): it costs 3 to 4 times as much for this workload, and it still needs work. Run heavy coding work in Paperclip with Codex on a ChatGPT plan. Run Hermes on an API key that the monthly credit of a plan pays for.**

| You are | Host | Heavy work | Hermes | Costs a month |
| --- | --- | --- | --- | --- |
| **One person, private projects** | A | Codex in Paperclip on your ChatGPT plan. Claude Code on your Claude plan, for runs that you start and watch | OpenAI API key, paid by the [credit of ChatGPT Pro](#plans-that-include-api-credit) | VM about £40 at 8 hours a day. ChatGPT Pro from £89, with $100 of API credit. GitHub Enterprise $21 per user |
| **One person or a small company, business use** | A | Codex on ChatGPT Business, one seat per person | OpenAI API key, paid by the credit of ChatGPT Business | The same VM and GitHub. ChatGPT Business Premium £90 per seat, with $100 of credit. Claude Team, if you want Claude: from $50 for two seats |
| **A company with strict data rules** | A, as a pilot without real data | API of a cloud provider under your own contract. No personal plan | Azure OpenAI. [Not built yet](#proposed) | The VM, GitHub, a paid Tailscale plan and usage |
| **You have your own Ubuntu machine** | B, later | As above | As above | Your machine |

Plan prices are list prices from the vendors' pages. We did not confirm whether the prices in pounds include VAT.

The bad news first:

- **Hermes cannot use a Claude plan** in a way that Anthropic allows. Its built-in Claude login pretends to be Claude Code, which Anthropic prohibits.
- **Hermes cannot use a ChatGPT plan directly yet.** The official sign-in is not in any Hermes release.
- **A Claude Pro, Max or Ultra plan is not for business use** if you live in the UK, the EEA or Switzerland.
- **Nobody knows how much heavy work fits into a plan.** The vendors do not publish it, so "a plan is cheaper" is likely, but not proven.
- **Nothing here is ready for production.** Option A has never run on a real subscription, and no AI sign-in has been recorded on a real host.

## Decided

The operator decided this on 2026-12-25:

1. **Support option A now.** It is the way to install release v0.10.0.
2. **Support option B later.** B is your own Ubuntu machine with only the kit. Its first backup without Azure is an encrypted local folder, with a clear warning to copy it elsewhere. Tailscale stays required, because it keeps every port closed to the internet.
3. **The budget webhook of option A becomes optional, and stays on by default.** It is the only part that needs the Entra Application Administrator role. Without it, a stop because of cost depends on GitHub Actions alone.
4. **Hermes gets a short reviewed list of providers:** OpenAI, Azure OpenAI and an Anthropic API key. A Claude plan was also asked for. It stays blocked until Anthropic allows it ([why](#hermes)).
5. **Heavy work goes to a plan where the vendor allows it.** API keys are for limited work.
6. **Option C is tested, and it is built only if it is cheaper and easy to manage.** The prices say that it is not cheaper ([Cost](#cost)).

## Proposed

1. **Do not build option C.** Limit its test to one day, after option A works, for about £5 ([the test](#a-one-day-test-of-option-c)). It answers what documents cannot.
2. **Make the VM cheaper and quieter instead.** Measure the real memory use. If both applications fit into 8 GiB, the smaller VM costs £25 instead of £40 at 8 hours a day. Automate the updates of Docker and Tailscale.
3. **Give the Codex login the same protection as the Claude login:** its own volume that no backup contains, and one run at a time.
4. **Add the ChatGPT plan to Hermes when OpenAI's official sign-in is in a Hermes release.** Off by default, for one person.
5. **Watch one design as the possible long-term successor:** a small VM for Paperclip and the database, and agent work in Azure microVMs that stop when they finish. Paperclip [merged a provider for it](https://github.com/paperclipai/paperclip/pull/26709) on 2026-12-22. It is in no release yet.
6. **One kit for all.** A and B run the same files, images and commands. A difference is a setting, not a second kit.

## The hosting options

The agents run in containers on every option. The choice is **who operates the machine**, not "Docker or a VM".

- **A. Azure VM, operated by this project.** Terraform creates one Ubuntu 24.04 VM. GitHub Actions deploys, backs up, stops and removes it.
- **B. Your own machine, with only the kit.** One dedicated Ubuntu 24.04 machine at home, at a provider or in any cloud. You do everything by hand. The kit takes over the whole machine, so do not use a shared Docker host. Docker Desktop on Windows or a Mac does not work.
- **C. Managed containers,** such as Azure Container Apps. There is no operating system to manage. This project has no code for it.

The type of AI sign-in does not depend on this choice. The kit signs in inside a container, and Anthropic says that you can run Claude Code ["in any Docker or OCI container image"](https://code.claude.com/docs/en/sandbox-environments). OpenAI documents the Codex sign-in for ["a remote or headless environment"](https://learn.chatgpt.com/docs/auth) and for a Docker container.

### Cost

Calculated from the [Azure Retail Prices API](https://prices.azure.com/api/retail/prices?currencyCode=GBP&$filter=armRegionName%20eq%20%27uksouth%27%20and%20armSkuName%20eq%20%27Standard_B4as_v2%27), UK South, GBP, before tax, read on 2026-12-25. These are list prices and no bills. AI usage, GitHub, Tailscale, backup storage and logs are not included.

| Design | 24 hours a day (730 h) | 12 hours (365 h) | 8 hours (243.3 h) |
| --- | --- | --- | --- |
| **A, both applications:** 4 vCPU, 16 GiB (B4as_v2) | £103, not possible today | £56 | £40 |
| **A, one application:** 2 vCPU, 8 GiB (B2as_v2) | £56, not possible today | £32 | £25 |
| **C, Dedicated plan:** 4 vCPU, 16 GiB, both applications | £328 | £204 | £162 |
| **C, Consumption plan:** 4 vCPU, 8 GiB, always active | £364 | £191 | £133 |
| **C, Consumption plan,** completely idle all day | £124 | | |

- **A** = hours × £0.129628 (or £0.064814) + £8.82. The £8.82 is always charged: data disk £4.03, system disk £2.01, IP address £2.78. The template sets no size for the system disk, so its price assumes 32 GiB.
- **C, Dedicated** = hours × (4 × £0.061656 + 16 × £0.005062) + 730 × £0.076251 plan fee + £19.74 for the load balancer, address and files + £13.82, £8.53 or £6.77 for a small PostgreSQL server. It assumes that the machine behind it goes to zero when the applications stop. That is not tested.
- **C, Consumption** = hours × £0.4612 − £5.76 free amount + the same network, files and database.
- [ADR 0001](0001-azure-deployment.md#cost-guardrails) still shows £50 and £67 for A. It uses £0.142 an hour and £15.2 of fixed cost. It should be corrected after the first real bill.
- **Reservations:** a one-year reservation pays only above 430 hours a month, and a three-year one above 277. The daily stop saves more today. Do not buy one before the use is measured.
- **On AWS** the order is the same. In London, a VM with 4 vCPU and 16 GiB ([EC2](https://aws.amazon.com/ec2/pricing/on-demand/) t3a.xlarge) costs about $73 at 12 hours a day. [Fargate](https://aws.amazon.com/fargate/pricing/) with 4 vCPU, 8 GiB, a database and files costs about $116.

### Why option C is not cheaper

Containers are cheap when they scale to zero. This workload does not:

- **It stays on.** Paperclip has timers. Hermes holds open chat connections, and its source says that such a platform ["cannot scale to zero"](https://github.com/NousResearch/hermes-agent/blob/v0.23.4/gateway/scale_to_zero.py).
- **It cannot scale out.** Two Hermes gateways [must never share one data folder](https://github.com/NousResearch/hermes-agent/blob/v0.23.4/website/docs/user-guide/docker.md), and one Codex login must serve one stream of jobs. But Container Apps "might temporarily" run [more replicas than expected](https://learn.microsoft.com/en-us/azure/container-apps/scale-app) during maintenance.
- **The image is probably too big for the cheap plan.** The limit is ["up to 8 GB"](https://learn.microsoft.com/en-us/azure/container-apps/containers). The Paperclip image is about 5 GB compressed and about 11.2 GB unpacked. Microsoft does not say which size counts.
- **Security would get weaker in two places.** Container Apps ["doesn't support encryption in transit for NFS file shares"](https://learn.microsoft.com/en-us/azure/container-apps/storage-mounts), and its settings have no place for the capability limits that the kit uses.
- **It is a new product.** Backup, restore, upgrade, cost stop and tests would have to be written again.

What C would save is the care of the operating system. That saving is small: Ubuntu [installs security updates by default](https://documentation.ubuntu.com/server/how-to/software/automatic-updates/), and the daily stop and start loads a new kernel. Docker and Tailscale are the gap.

**For companies:** if your rules forbid virtual machines, C could be right although it costs about £120 to £150 more a month at 8 to 12 hours a day. If you already run Kubernetes, look at that first.

### A one-day test of option C

Use a Dedicated D4 profile, because the published image may not fit the Consumption plan. Eight hours cost about £3.23 (8 × £0.4039) plus about £1 for network, files and database. Delete the resource group afterwards. The test answers:

1. Do the unchanged images start, and do they keep their file rights on a network share after a restart?
2. Does Tailscale work there without extra rights?
3. Does a sign-in from the container console survive a restart?
4. Do two copies ever run at the same time during an update?
5. How much CPU and memory do the applications use when they are idle?

### Can option B be tested on Azure?

**Yes.** Create a plain Ubuntu 24.04 VM in its own resource group, without a managed identity, and install the kit by hand. Two days cost about £6.80 without a stop, or £2.65 at 8 hours a day. No GitHub Enterprise is needed. It also tests the installer that option A uses.

It does not prove that containers stay away from other devices in a home or office network, that a backup works without Azure, or that the kit runs on other hardware.

## AI sign-in

Three rules hold on every host:

- **One plan serves one person.** Both vendors forbid sharing. OpenAI forbids ["using one user's subscription to fulfill another user's requests"](https://openai.com/policies/sign-in-with-chatgpt-terms).
- **Nobody works around the terms.** The kit does not change how a tool names itself, and it does not pass a plan on as an API.
- **An API key is the safe choice when a case is unclear.** Both vendors prefer it for automation or third-party tools.

### Paperclip

| Sign-in | What the vendor says | In the kit |
| --- | --- | --- |
| **Codex on a ChatGPT plan, also without a person** | **Documented,** for Plus, Pro, Business and Enterprise ([plans](https://learn.chatgpt.com/docs/pricing)). It is an advanced way for ["trusted private automation"](https://learn.chatgpt.com/docs/auth/ci-cd-auth). Conditions: one stream of jobs per login, and no public repositories | Yes, through Paperclip's OpenAI connector. That login is in the database and the backups, and Paperclip does not limit it to one run. Use one agent with `maxConcurrentRuns: 1` |
| **Codex with an access token** | **Documented** for ["a script, scheduled job, or CI runner"](https://learn.chatgpt.com/docs/enterprise/access-tokens), on ChatGPT Business and Enterprise only | Not tested |
| **Claude Code on a Claude plan, a person starts and watches** | **Documented:** you may sign in to the unmodified program with your own plan, ["including where a platform hosts Claude Code"](https://code.claude.com/docs/en/legal-and-compliance) | Yes, opt-in, for one human user. The login is on its own volume, and no backup contains it. One setting in the guide is wrong today: with on-demand wakes off, you cannot start the agent either |
| **Claude Code on a Claude plan, started by Paperclip without a person** | **Unclear.** Anthropic prefers API keys for third-party tools and prohibits attempts ["to route third-party traffic against subscription limits"](https://support.claude.com/en/articles/13189465-log-in-to-your-claude-account). It does not name Paperclip | Refused, and it stays refused until Anthropic answers |
| **Claude on a Claude plan, without a person, in Anthropic's own service** | **Documented:** [scheduled tasks](https://code.claude.com/docs/en/routines) "draw down subscription usage the same way interactive sessions do". A timer, an API call or a GitHub event can start them | Needs nothing from the kit. The work runs at Anthropic, not on your host |
| **Claude or OpenAI API key** | **Documented** | Yes, as a secret of one agent. It is in the database and the backups |

Two more points on Codex. Use the plain `codex exec` way (`codex_local` with `engine: "cli"`), because OpenAI documents that one. Paperclip Runner uses another interface, and OpenAI says that its sign-in ["has never been permitted for commercial or hosted services"](https://learn.chatgpt.com/docs/app-server). Local and open-source applications may keep using it.

### Hermes

| Sign-in | What the vendor says | In the kit |
| --- | --- | --- |
| **OpenAI API key** | **Documented.** The credit of a ChatGPT Pro or Business plan pays first | Yes. It is the only choice today |
| **Azure OpenAI, or an Anthropic API key** | **Documented** | Decided, not built. Hermes supports both at the pinned version |
| **ChatGPT plan through Nous Portal** | **Documented:** OpenAI [lists Hermes Agent](https://learn.chatgpt.com/docs/sign-in-with-chatgpt), with a link to Nous Portal. But Nous also gets ["the responses, usage information"](https://portal.nousresearch.com/privacy), and it [may train on data](https://portal.nousresearch.com/terms) unless its Privacy Mode is on | Refused. Not a good default for company data |
| **ChatGPT plan with OpenAI's official sign-in** | **Documented** for [open-source and locally hosted apps](https://developers.openai.com/siwc/token-sharing-open-source), also on a [VM of your own](https://developers.openai.com/siwc/token-sharing-open-source/self-hosted-vms). Unclear for managed containers and for a company server | Waits for Hermes: the [change](https://github.com/NousResearch/hermes-agent/pull/128926) is open and not merged |
| **ChatGPT plan with the login that Hermes has today** (`openai-codex`) | **Unclear.** It reuses the identity of the Codex program and [is not the official sign-in](https://github.com/NousResearch/hermes-agent/issues/162656) | Refused |
| **Claude plan with the login that Hermes has today** | **Not allowed.** Hermes [presents itself as Claude Code](https://github.com/NousResearch/hermes-agent/blob/v0.23.4/agent/anthropic_adapter.py). Anthropic prohibits tools that ["misrepresent their identity"](https://support.claude.com/en/articles/13189465-log-in-to-your-claude-account) | Refused |
| **Claude plan through the [Nous plugin](https://github.com/NousResearch/hermes-official-plugins)** that drives Claude Code | **Unclear.** Experimental, and users report refused requests | Refused |

So Hermes does the light work, and heavy work goes to a Paperclip agent. No provider may fall back to another one without a message, because that could move work from a plan to a paid key.

### Plans that include API credit

This is the cheapest clean way to pay for Hermes, and it works with the OpenAI key that the kit already supports.

| Plan | Price a month | API credit a month |
| --- | --- | --- |
| [ChatGPT Pro](https://chatgpt.com/pricing/) | from £89 | [$100, $200 or $500](https://developers.openai.com/api/docs/guides/chatgpt-api-credits), by Pro tier |
| [ChatGPT Business](https://openai.com/business/pricing/), from one seat | £18 Standard, £90 Premium | $20 or $100 per seat, at most $500 |
| Claude Max, Ultra | from $100, $200 | [$100, $200](https://support.claude.com/en/articles/17154008-monthly-api-credits-for-max-ultra-and-team-plans) |
| [Claude Team](https://support.claude.com/en/articles/9266767-what-is-the-team-plan), from two seats | $25 Standard, $125 Premium per seat | $20 or $100 per seat, at most $500 |

- You claim the credit once, after seven days on the plan, and use a key of the **linked** API organization. Unused credit is lost at the end of the month.
- Leave automatic top-up off. Then requests stop when the credit is used up.
- The OpenAI credit does not pay for Codex with an API key. The Claude credit does not pay for Claude in Azure, AWS or Google Cloud. Whether it pays for Claude Code runs that Paperclip starts with an API key is unclear, because two Anthropic pages differ.

**Is a plan cheaper than an API key for heavy work?** An example with an assumed task of 0.2M new input tokens, 4M cached input tokens and 0.04M output tokens, at the [API prices](https://developers.openai.com/api/docs/pricing) of GPT-6.2 Sol: 0.2 × $2.50 + 4 × $0.10 + 0.04 × $10 = **$1.30**. A plan for $100 is then cheaper from 77 such tasks a month, if they fit into the plan. Run 20 of your own tasks and read the usage page. For Claude, do it after 3 January 2027: until then, plan use [counts half](https://support.claude.com/en/articles/19096155).

### Before you use a Claude plan

Anthropic's [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) cover Free, Pro, Max and Ultra. The version for UK residents says: "You agree not to use our Services for any commercial or business purposes". The version for the EEA and Switzerland says the same, and the US version has no such sentence. For business use there, take Claude Team, Claude Enterprise or an API key. OpenAI's [terms for Europe](https://openai.com/policies/eu-terms-of-use/) do provide for business use of a personal plan.

## Company data and GDPR

**This project does not make you compliant.** You stay responsible for the legal basis, the contracts, the risk assessment and the deletion of data. What your own Azure account solves is the hosting question: you choose the account, the region and who has access, and there is no extra hosting vendor.

What stays open:

- **Every AI provider receives the prompts of its agents.** Its contract decides about training, storage and region. This matters more than the host.
- **Use a business contract for company data.** OpenAI offers a [data processing addendum](https://openai.com/enterprise-privacy/) for ChatGPT Business, Enterprise and the API. Anthropic's is [part of its Commercial Terms](https://privacy.claude.com/en/articles/7996862), which cover Team, Enterprise and the API. We found none for personal plans.
- **The region of the VM is not the region of the model.** In UK South, new Azure OpenAI models are mostly "Global", so prompts can be processed elsewhere. EU regions offer ["Data Zone"](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure-region-availability) deployments that stay in the EU. Claude in Azure has only [Global and US](https://platform.claude.com/docs/en/build-with-claude/claude-in-microsoft-foundry) deployments. Claude on [Amazon Bedrock](https://platform.claude.com/docs/en/build-with-claude/claude-in-amazon-bedrock) has an EU profile.
- **UK South is outside Microsoft's EU Data Boundary,** which covers [the EU and EFTA](https://learn.microsoft.com/en-us/privacy/eudb/eu-data-boundary-learn).
- **Backups limit deletion.** They are kept for 45 days, with a copy in a second region. Once the storage policy is locked, after the pilot end date, nobody can delete one in its first 30 days ([storage.tf](../../hosting/paperclip-hermes/terraform/modules/trust/storage.tf)).
- **One installation serves one group of people who trust each other.** The coding agents share the Paperclip container, and there they can read its master key and the AI logins.
- **Tailscale and GitHub are vendors too.** Companies need a paid Tailscale plan, because the free one is for ["non-commercial use"](https://tailscale.com/pricing).

## What works today

**Option A** has code for every part and offline tests. [Limits](../site/limits.md) lists what is switched off. Know these conditions before you start:

- GitHub Enterprise ([$21 per user a month](https://github.com/pricing), with a 30-day trial), because required reviewers on a private repository [need it](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments). The Owner role on each Azure subscription.
- It is not a 24/7 service. It stops after 8 hours by default and after 14 at most, and nothing starts it again.
- A new subscription has no cost forecast at first, and some types, such as Azure for Students, [cannot pass the cost checks](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/understand-cost-mgt-data).

**Option B** is not supported yet. These gaps come first:

1. No page leads from the download to a running system, and the single steps are in the wrong order around Tailscale.
2. `sfctl configure-install` accepts only an Azure VM as the host.
3. The installer does not create `/opt/software-factory/current`, but the nightly backup uses it.
4. The nightly backup needs an Azure storage account.
5. No CI job runs the whole installer. This concerns option A too.
6. Nobody has tested whether the containers can reach the local network.
7. The kit does not encrypt the disk, and it does not create the `admin` user that the documented commands expect.

B is called supported when these gaps are closed and one install on a real machine is recorded.

## AWS later

Most of the kit does not depend on Azure. The Terraform stacks and many Python tools do. A version for AWS needs its own stacks beside the Azure ones, and at least four parts need another design: backup upload, commands on the host, the first-start file and the sign-in from GitHub.

There is no date for it. Until then, an EC2 machine with Ubuntu 24.04 is option B, and nobody has tested it. Do not add a general cloud interface now: Terraform ["intentionally does not attempt to abstract"](https://developer.hashicorp.com/terraform/language/modules/develop/composition) over different clouds, and a shared interface should come from two working versions.

## Alternatives not taken

- **Only Hermes or only Paperclip in managed containers.** Each costs more than the small VM that can run it.
- **Azure App Service for Paperclip.** About £61 all day and £54 at 8 hours a day, against £56 and £25 for the small VM. Microsoft advises against [databases such as SQLite](https://learn.microsoft.com/en-us/azure/app-service/configure-connect-to-azure-storage) on its storage, so Hermes would need another home.
- **Azure Container Apps Sandboxes.** Strong isolation, but [no availability promise](https://learn.microsoft.com/en-us/azure/reliability/reliability-container-apps-sandboxes), and the same price per second as the Consumption plan.
- **Azure Container Instances.** File shares are [limited to CIFS](https://learn.microsoft.com/en-us/azure/container-instances/container-instances-volume-azure-files), and PostgreSQL needs real file rights.
- **Azure Kubernetes Service.** It fits organizations that already run it. For one installation it costs more than the VM.
- **Weaker approvals for smaller GitHub plans.** Approval before a deployment is a main control of ADR 0001.

## Open questions

- **For Anthropic:** may one subscriber use a self-hosted open-source tool that starts the unmodified Claude Code on a schedule, on the subscriber's own plan? Does the answer differ for Claude Team?
- **For OpenAI:** does a kit that a company hosts for itself count as "remotely hosted"? May a ChatGPT login be stored in a managed container service?
- **For the first live test:** does each sign-in work and survive a restart? How much memory and CPU do the applications use?
