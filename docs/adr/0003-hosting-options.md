# ADR 0003: Where to run the kit, and how to pay for the AI

- **Status:** Accepted, 2026-12-25, but only for the list [Decided](#decided). Everything in [Proposed](#proposed) is a recommendation and is not accepted yet.
- **Applies to:** `hosting/paperclip-hermes/`. It changes no code and no setting. [ADR 0001](0001-azure-deployment.md) stays the design of the Azure option. Release v0.10.1 contains option A only, and this ADR adds nothing to it.
- **Changed on 2026-12-26:** the code after v0.10.1 has an opt-in setting, `always_on`, that lets option A run 24 hours a day ([issue 211](https://github.com/agenticcodingops/software-factory/issues/211)). It has never run on a real Azure server and is not supported yet. The recommendation below does not change.
- **Also on 2026-12-26:** the code after v0.10.1 can change the size of the VM of option A in one approved run ([Change the size](../operator/first-deploy.md#change-the-size), [issue 212](https://github.com/agenticcodingops/software-factory/issues/212)). It has never run on a real Azure server.
- **Changed on 2026-12-26 for Hermes:** the code after v0.10.1 also accepts Azure OpenAI and an Anthropic API key ([issue 225](https://github.com/agenticcodingops/software-factory/issues/225)). Both have offline tests only. No live call is recorded.
- **Facts:** terms, plans, prices and product facts were read on 2026-12-25 and change often. Check them again before you rely on them. This is not legal advice.
- **Words:** the "operator" is the person accountable for a repository. "The kit" is the [Docker Compose kit](../../hosting/paperclip-hermes/kit/README.md). "Plan" means a ChatGPT or Claude subscription. "Documented" means that a page of the vendor describes this kind of use. It does not mean that the vendor names this kit. "Unclear" means that we found no statement that settles it.

## Recommendation

**Host on one small Azure VM that stops every day (option A). Do not build a version for managed containers (option C): it costs 3 to 4 times as much while the applications run, and it still needs work. Run heavy coding work in Paperclip with Codex on a ChatGPT plan. Run Hermes on an API key that the monthly credit of a plan pays for.**

| You are | Host | Heavy work | Hermes | Costs a month |
| --- | --- | --- | --- | --- |
| **One person, private projects** | A | Codex in Paperclip on your ChatGPT plan. Claude Code on your Claude plan, for runs that you start and watch | OpenAI API key, paid by the [credit of ChatGPT Pro](#plans-that-include-api-credit) | **About £145 to £161:** VM £40 at 8 hours a day, ChatGPT Pro £89 with $100 of API credit, GitHub Enterprise £16 or £32 ([one or two seats](#what-works-today)) |
| **One person or a small company, business use** | A | Codex on ChatGPT Business, one seat per person | OpenAI API key, paid by the credit of ChatGPT Business | The same VM and GitHub. ChatGPT Business Premium £90 per seat, with $100 of credit. Claude Team, if you want Claude: from $50 for two seats |
| **A company with strict data rules** | A, as a pilot without real data | API of a cloud provider under your own contract. No personal plan. Not tested in this kit | Azure OpenAI. [Built, with offline tests only](#decided) | The VM, GitHub, a paid Tailscale plan and usage |
| **You have your own Ubuntu machine** | B, later | As above | As above | Your machine |

Plan prices are list prices from the vendors' pages. We did not confirm whether the prices in pounds include VAT. The Azure prices do not include it, so the totals are only a guide.

The bad news first:

- **Hermes cannot use a Claude plan** in a way that Anthropic documents. Its built-in Claude login pretends to be Claude Code, which Anthropic prohibits.
- **Hermes cannot use a ChatGPT plan in this kit yet.** There is a documented way for heavy coding work: Hermes starts OpenAI's own Codex program ([Hermes](#hermes)). It is decided and not built.
- **A Claude Pro, Max or Ultra plan is not for business use** if you live in the UK, the EEA or Switzerland.
- **We do not know how much heavy work fits into a plan.** The vendors do not publish it for tasks like these, so "a plan is cheaper" is likely, but not proven.
- **Nothing here is ready for production.** Option A has never run on a real subscription, and no AI sign-in has been recorded on a real host.

## Decided

The operator decided this on 2026-12-25:

1. **Support option A now.** It is the way to install release v0.10.1.
2. **Support option B later.** B is your own Ubuntu machine with only the kit. Its first backup without Azure is an encrypted local folder, with a clear warning to copy it elsewhere. Tailscale stays required, because it keeps every port closed to the internet.
3. **The budget webhook of option A becomes optional, and stays on by default.** It is the only part that needs the Entra Application Administrator role. Without it, a stop because of cost depends on GitHub Actions alone. A host with `always_on` must keep it: `ph-plan` and `ph-deploy` refuse the setting without the webhook application, because that host has no daily stop by Azure.
4. **Hermes supports more than one way to pay, and the operator chooses:** an OpenAI API key, Azure OpenAI, an Anthropic API key (also one that the monthly [API credit](#plans-that-include-api-credit) of a Claude plan pays for), and a ChatGPT plan for heavy coding work through OpenAI's Codex program. The three API keys are built. Azure OpenAI and Anthropic have offline tests only, and come after release v0.10.1. The Codex program is not built. The Claude plan itself was also asked for. We found no way that Anthropic allows ([why](#hermes)), so this part cannot be built today.
5. **Heavy work goes to a plan where the vendor allows it.** API keys are for limited work.
6. **Option C is not built now.** The condition was that it is cheaper and easy to manage, and by list prices it is not cheaper ([Cost](#cost)). It gets a [one-day test](#a-one-day-test-of-option-c) for about £5, after option A works. The test answers what documents cannot.
7. **Make the VM cheaper and quieter instead.** Measure the real memory use. If both applications fit into 8 GiB, the smaller VM costs £25 instead of £40 at 8 hours a day. A VM with 2 vCPU and 16 GiB (E2as_v5) costs £33. [Automate the updates of Docker and Tailscale](../operator/first-deploy.md#docker-and-tailscale-update-by-themselves).

## Proposed

1. **Give the Codex login the same protection as the Claude login:** its own volume that no backup contains, and one run at a time.
2. **How Hermes hands heavy coding work to the Codex program:** off by default, for one person, with its own login in the tool sandbox. Add OpenAI's official sign-in later, when it is in a Hermes release.
3. **Watch one design as the possible long-term successor:** a small VM for Paperclip and the database, and agent work in Azure microVMs that stop when they finish. Paperclip [merged a provider for it](https://github.com/paperclipai/paperclip/pull/26709) on 2026-12-22. It is in no release yet.
4. **One kit for all.** A and B run the same files, images and commands. A difference is a setting, not a second kit.

## The hosting options

The agents run in containers on every option. The choice is **who operates the machine**, not "Docker or a VM".

- **A. Azure VM, operated by this project.** Terraform creates one Ubuntu 24.04 VM. GitHub Actions deploys, backs up, stops and removes it.
- **B. Your own machine, with only the kit.** One dedicated Ubuntu 24.04 machine at home, at a provider or in any cloud. You do everything by hand. The kit takes over the whole machine, so do not use a shared Docker host. Docker Desktop on Windows or a Mac does not work.
- **C. Managed containers,** such as Azure Container Apps. There is no operating system to manage. This project has no code for it.

The type of AI sign-in does not depend on this choice. The kit signs in inside a container, and Anthropic says that Claude Code can run ["in any Docker or OCI container image"](https://code.claude.com/docs/en/sandbox-environments). OpenAI documents the Codex sign-in for ["a remote or headless environment"](https://learn.chatgpt.com/docs/auth) and for a Docker container.

### Cost

Calculated from the [Azure Retail Prices API](https://prices.azure.com/api/retail/prices?currencyCode=GBP&$filter=armRegionName%20eq%20%27uksouth%27%20and%20armSkuName%20eq%20%27Standard_B4as_v2%27), UK South, GBP, before tax, read on 2026-12-25. These are list prices and no bills. AI usage, GitHub, Tailscale, backup storage and logs are not included. GitHub Enterprise costs the same for A and C.

| Design | 24 hours a day (730 h) | 12 hours (365 h) | 8 hours (243.3 h) |
| --- | --- | --- | --- |
| **A, both applications:** 4 vCPU, 16 GiB (B4as_v2) | £103, only with `always_on`, not proven | £56 | £40 |
| **A, one application:** 2 vCPU, 8 GiB (B2as_v2) | £56, only with `always_on`, not proven | £32 | £25 |
| **C, Dedicated plan:** 4 vCPU, 16 GiB, both applications | £328 | £204 | £162 |
| **C, Consumption plan:** 4 vCPU, 8 GiB, always active | £364 | £191 | £133 |
| **C, Consumption plan,** completely idle all day | £124 | | |

- **A** = hours × £0.129628 (or £0.064814) + £8.82. The £8.82 is always charged: data disk £4.03, system disk £2.01, IP address £2.78. The template sets no size for the system disk, so its price assumes 32 GiB.
- **C, Dedicated** = hours × (4 × £0.061656 + 16 × £0.005062) + 730 × £0.076251 plan fee + £19.74 for the load balancer, address and files + £13.82, £8.53 or £6.77 for a small PostgreSQL server. It assumes that the machine behind it goes to zero when the applications stop. That is not tested. If it does not, C costs about £320 at any schedule.
- **C, Consumption** = hours × £0.4612 − £5.76 free amount + the same network, files and database. The idle row uses the lower idle price. Real use lies between the two rows, and nobody has measured where.
- **Is this fair to C?** C pays for a managed database and a private network, and A runs its database on the VM. Without both, the cheapest C at 8 hours would still cost about £110. C is made to run all day. A does it only with `always_on`, which nobody has tested on Azure, and with a pause every night for the backup.
- [ADR 0001](0001-azure-deployment.md#cost-guardrails) still shows £50 and £67 for A. It uses £0.142 an hour and £15.2 of fixed cost. It should be corrected after the first real bill.
- **Set the budget first.** The example settings give a budget of £80, which lasts a month at 8 hours a day. The examples in release v0.10.1 gave 20: Azure then stops the VM in the second week. See [Check your budget](../operator/cost.md#check-your-budget-before-the-first-month). For 24 hours a day, see [the budget for it](../operator/cost.md#budget-for-a-server-that-runs-24-hours-a-day).
- **Reservations:** a one-year reservation pays only above 430 hours a month, and a three-year one above 277. Measure first.
- **On AWS** the order is the same. In London, a VM with 4 vCPU and 16 GiB ([EC2](https://aws.amazon.com/ec2/pricing/on-demand/) t3a.xlarge) costs about $73 at 12 hours a day. [Fargate](https://aws.amazon.com/fargate/pricing/) with 4 vCPU, 8 GiB, a database and files costs about $116.

### Why option C is not cheaper

Containers are cheap when they scale to zero. This workload does not:

- **It stays on.** Paperclip has timers. Hermes holds open chat connections, and its source says that such a platform ["cannot scale to zero"](https://github.com/NousResearch/hermes-agent/blob/v0.23.4/gateway/scale_to_zero.py).
- **It cannot scale out.** Two Hermes gateways [must never share one data folder](https://github.com/NousResearch/hermes-agent/blob/v0.23.4/website/docs/user-guide/docker.md), and one Codex login must serve one stream of jobs. But Container Apps "might temporarily" run [more replicas than expected](https://learn.microsoft.com/en-us/azure/container-apps/scale-app) during maintenance.
- **The image is probably too big for the cheap plan.** The limit is ["up to 8 GB"](https://learn.microsoft.com/en-us/azure/container-apps/containers). The Paperclip image is about 5 GB compressed and about 11.2 GB unpacked. Microsoft does not say which size counts.
- **Security would get weaker in two places.** Container Apps ["doesn't support encryption in transit for NFS file shares"](https://learn.microsoft.com/en-us/azure/container-apps/storage-mounts), and its settings have no place for the capability limits that the kit uses.
- **It is a new product.** Backup, restore, upgrade, cost stop and tests would have to be written again.

What C would save is the care of the operating system. That saving is small: Ubuntu [installs security updates by default](https://documentation.ubuntu.com/server/how-to/software/automatic-updates/), and the daily stop and start loads a new kernel. After v0.10.1, a host that is on at night also reboots at about 04:00 when an update needs it. Docker and Tailscale are the gap.

**For companies:** if your rules forbid virtual machines, C could be right although it costs about £120 to £150 more a month at 8 to 12 hours a day. If you already run Kubernetes, look at that first.

### A one-day test of option C

Use a Dedicated D4 profile, because the published image may not fit the Consumption plan. Eight hours cost about £3.23 (8 × £0.4039) plus about £1 for network, files and database. Delete the resource group afterwards. The test answers:

1. Do the unchanged images start, and do they keep their file rights on a network share after a restart?
2. Does Tailscale work there without extra rights?
3. Does a sign-in from the container console survive a restart?
4. Do two copies ever run at the same time during an update?
5. How much CPU and memory do the applications use when they are idle?

### Can option B be tested on Azure?

**Yes.** Create a plain Ubuntu 24.04 VM in its own resource group, without a managed identity, and install the kit by hand. Two days cost about £6.80 without a stop, or £2.65 at 8 hours a day. It also tests the installer that option A uses. It needs no GitHub Enterprise, so as a permanent setup it would cost £16 to £32 a month less than A. In return you do every upgrade, backup and stop by hand, and the gaps [below](#what-works-today) are open.

It does not prove that containers stay away from other devices in a home or office network, that a backup works without Azure, or that the kit runs on other hardware.

## AI sign-in

Three rules hold on every host:

- **One plan serves one person.** Both vendors forbid sharing. OpenAI forbids ["using one user's subscription to fulfill another user's requests"](https://openai.com/policies/sign-in-with-chatgpt-terms).
- **Nobody works around the terms.** The kit does not change how a tool names itself, and it does not pass a plan on as an API.
- **An API key is the safe choice when a case is unclear.** OpenAI calls it ["the right way to authenticate automation"](https://learn.chatgpt.com/docs/auth/ci-cd-auth). Anthropic calls it ["the preferred way"](https://support.claude.com/en/articles/13189465-log-in-to-your-claude-account) for third-party tools.

### Paperclip

| Sign-in | What the vendor says | In the kit |
| --- | --- | --- |
| **Codex on a ChatGPT plan, also without a person** | **Documented,** for Plus, Pro, Business and Enterprise: "Codex SDK, codex exec, and scriptable workflows" ([plans](https://learn.chatgpt.com/docs/pricing)). It is an advanced way for ["trusted private automation"](https://learn.chatgpt.com/docs/auth/ci-cd-auth). Conditions: one stream of jobs per login, and no public repositories. OpenAI does not name Paperclip | Yes, through Paperclip's OpenAI connector, which runs OpenAI's own device sign-in. That login is in the database and the backups, and Paperclip does not limit it to one run. Use one agent with `maxConcurrentRuns: 1` |
| **Codex with an access token** | **Documented** for ["a script, scheduled job, or CI runner"](https://learn.chatgpt.com/docs/enterprise/access-tokens), on ChatGPT Business and Enterprise only | Not tested |
| **Claude Code on a Claude plan, a person starts and watches** | **Documented** for the unmodified program and your own plan, ["including where a platform hosts Claude Code"](https://code.claude.com/docs/en/legal-and-compliance). Conditions on that page: no sign-in method is removed, each person uses their own account, and nobody else collects or stores the login | Yes, opt-in, for one human user. The login is on its own volume, and no backup contains it. Leave `wakeOnDemand` on: with it off, you cannot start the agent either, and the guide is easy to misread here |
| **Claude Code on a Claude plan, started by Paperclip without a person** | **Unclear.** For it: a one-year token exists for ["CI pipelines, scripts"](https://code.claude.com/docs/en/authentication), and Anthropic says that `claude -p` and "third-party app usage" ["still draw from your subscription limits"](https://support.claude.com/en/articles/15036540). Against it: plan limits assume "ordinary, individual usage", and Anthropic prohibits attempts ["to route third-party traffic against subscription limits"](https://support.claude.com/en/articles/13189465-log-in-to-your-claude-account). The same page reserves the right to charge the use of third-party tools to paid usage credits instead of the plan, so it could also cost extra. It does not name Paperclip | Refused, and it stays refused until Anthropic answers |
| **Claude on a Claude plan, without a person, in Anthropic's own service** | **Documented:** [scheduled tasks](https://code.claude.com/docs/en/routines) "draw down subscription usage the same way interactive sessions do". A timer, an API call or a GitHub event can start them. It is a research preview | Needs nothing from the kit. The code and the work are at Anthropic, not on your host |
| **Claude or OpenAI API key** | **Documented** | Yes, as a secret of one agent. It is in the database and the backups |

Three more points on Codex:

- **Use the plain `codex exec` way:** `codex_local` with `runner: "legacy"` and `engine: "cli"`. OpenAI documents that one. Without them, Paperclip on Linux selects its own Runner, which uses the Codex app-server. The [kit guide](../../hosting/paperclip-hermes/kit/README.md#billing-path-per-agent) uses this way. OpenAI says that this sign-in ["has never been permitted for commercial or hosted services"](https://learn.chatgpt.com/docs/app-server). Existing local and open-source applications may keep using it.
- **Paperclip also reads your plan usage** with the stored login, from an address that is ["not a promise of a stable public API"](https://github.com/paperclipai/paperclip/blob/v2026.1214.0/doc/connections/AI-CONNECTIONS.md). We found no statement from OpenAI about this.
- **Codex has its own sandbox, and it ["may not work"](https://learn.chatgpt.com/docs/agent-approvals-security) in a container.** Then OpenAI says to let the container isolate it and to turn that sandbox off. In the Paperclip container, this means that a run can read everything that the container holds. Measured on 2026-12-28 with the pinned Paperclip image and the limits of the kit: the sandbox cannot start, and Paperclip turns it off by default. With a weaker container it starts, but it only stops writing outside the work folder, and reading stays possible. So the container stays as strict as it is.

### Hermes

| Sign-in | What the vendor says | In the kit |
| --- | --- | --- |
| **OpenAI API key** | **Documented.** The credit of a ChatGPT Pro or Business plan pays first | Yes. It is the default |
| **Azure OpenAI, or an Anthropic API key** | **Documented** | Built, with offline tests only, after v0.10.1 ([how to choose](../../hosting/paperclip-hermes/kit/README.md#choose-the-provider-of-hermes)) |
| **Heavy coding work through the Codex program, on a ChatGPT plan.** Hermes starts `codex exec` | **Documented** for scripts, with the same conditions as in Paperclip. Hermes has a [skill](https://github.com/NousResearch/hermes-agent/blob/v0.23.4/skills/autonomous-ai-agents/codex/SKILL.md) for it. OpenAI does not name Hermes. If other people can write to Hermes, their work must not use your plan | [Decided](#decided), not built. The tool sandbox has no Codex and no login. A login there can be read by commands that Hermes runs |
| **The whole conversation through the Codex program,** with the [Codex runtime](https://github.com/NousResearch/hermes-agent/blob/v0.23.4/website/docs/user-guide/features/codex-app-server-runtime.md) of Hermes | **Allowed for local and open-source applications that already use it,** and never ["for commercial or hosted services"](https://learn.chatgpt.com/docs/app-server). OpenAI does not say what a private server of your own is | Refused. Its commands would run beside the keys of Hermes, outside the tool sandbox. Memory and subagents do not work in it |
| **ChatGPT plan through Nous Portal** | **Documented:** OpenAI [lists Hermes Agent](https://learn.chatgpt.com/docs/sign-in-with-chatgpt), with a link to Nous Portal. But Nous also gets ["the responses, usage information"](https://portal.nousresearch.com/privacy), and it [may train on data](https://portal.nousresearch.com/terms) unless its Privacy Mode is on | Refused. Not a good default for company data |
| **ChatGPT plan with OpenAI's official sign-in** | **Documented** for [open-source and locally hosted apps](https://developers.openai.com/siwc/token-sharing-open-source), also on a [VM of your own](https://developers.openai.com/siwc/token-sharing-open-source/self-hosted-vms). But the [terms](https://openai.com/policies/sign-in-with-chatgpt-terms) say that stored logins must be "local", "not in a remote or managed environment". So ask OpenAI before a company or a managed container uses it | Waits for Hermes: the [change](https://github.com/NousResearch/hermes-agent/pull/128926) is open and not merged |
| **ChatGPT plan with the login that Hermes has today** (`openai-codex`) | **Unclear.** It reuses the identity of the Codex program and [is not the official sign-in](https://github.com/NousResearch/hermes-agent/issues/162656) | Refused |
| **Claude plan with the login that Hermes has today** | **Not allowed.** Hermes [presents itself as Claude Code](https://github.com/NousResearch/hermes-agent/blob/v0.23.4/agent/anthropic_adapter.py). Anthropic prohibits tools that ["misrepresent their identity"](https://support.claude.com/en/articles/13189465-log-in-to-your-claude-account) | Refused |
| **Claude plan through the Claude Code program,** started by Hermes or by the [Nous plugin](https://github.com/NousResearch/hermes-official-plugins) | **Unclear,** for the same reasons as in Paperclip. The plugin is experimental, and users report refused requests | Refused |

So today Hermes does the light work, and you give heavy work to a Paperclip agent yourself: the kit gives Hermes no access to Paperclip. No provider may fall back to another one without a message, because that could move work from a plan to a paid key.

### Plans that include API credit

This is the cheapest clean way to pay for Hermes, and it works with the API keys that the kit supports.

| Plan | Price a month | API credit a month |
| --- | --- | --- |
| [ChatGPT Pro](https://chatgpt.com/pricing/) | from £89 | [$100, $200 or $500](https://developers.openai.com/api/docs/guides/chatgpt-api-credits), by Pro tier |
| [ChatGPT Business](https://openai.com/business/pricing/), from one seat | £18 Standard, £90 Premium | $20 or $100 per seat, at most $500 |
| Claude Max, Ultra | from $100, $200 | [$100, $200](https://support.claude.com/en/articles/17154008-monthly-api-credits-for-max-ultra-and-team-plans) |
| [Claude Team](https://support.claude.com/en/articles/9266767-what-is-the-team-plan), from two seats | $25 Standard, $125 Premium per seat | $20 or $100 per seat, at most $500 |

- You claim the credit once, after seven days on the plan, and use a key of the **linked** API organization. Unused credit is lost at the end of the billing cycle. The first OpenAI credit covers only the rest of the current cycle. A Business workspace that pays for a year gets the credit of the whole year at once.
- Leave automatic top-up off, and check that the organization has no purchased credit. Then requests stop soon after the plan credit is used up. Purchased credit would be spent next.
- The OpenAI credit does not pay for Codex with an API key. The Claude credit does not pay for Claude in Azure, AWS or Google Cloud. Whether it pays for Claude Code runs that Paperclip starts with an API key is unclear, because two Anthropic pages differ.

**Is a plan cheaper than an API key for heavy work?** An example with an assumed task of 0.2M new input tokens, 4M cached input tokens and 0.04M output tokens, at the [API prices](https://developers.openai.com/api/docs/pricing) of GPT-6.2 Sol: 0.2 × $2.50 + 4 × $0.10 + 0.04 × $10 = **$1.30**. A plan for $100 is then cheaper from 77 such tasks a month, if they fit into the plan. Run 20 of your own tasks and read the usage page. For Claude, do it after 3 January 2027: until then, plan use [counts half](https://support.claude.com/en/articles/19096155).

### Before you use a Claude plan

Anthropic's [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) cover Free, Pro, Max and Ultra. The version for UK residents says: "You agree not to use our Services for any commercial or business purposes". The version for the EEA and Switzerland says the same, and the US version has no such sentence. For business use there, take Claude Team, Claude Enterprise or an API key. OpenAI's [terms for Europe](https://openai.com/policies/eu-terms-of-use/) do provide for business use of a personal plan.

## Company data and GDPR

**This project does not make you compliant.** You stay responsible for the legal basis, the contracts, the risk assessment and the deletion of data. What your own Azure account solves is the hosting question: you choose the account, the region and who has access, and there is no extra hosting vendor.

What stays open:

- **Every AI provider receives the prompts of its agents.** Its contract decides about training, storage and region. This matters more than the host.
- **Use a business contract for company data.** OpenAI offers a [data processing addendum](https://openai.com/enterprise-privacy/) for ChatGPT Business, Enterprise and the API. Anthropic's is [part of its Commercial Terms](https://privacy.claude.com/en/articles/7996862), which cover Team, Enterprise and the API. We found none for personal plans. On Free, Plus and Pro, OpenAI [may use your content for training](https://help.openai.com/en/articles/5722486), Codex tasks included, until you turn that off. Claude Free, Pro and Max have a [similar setting](https://privacy.claude.com/en/articles/10023580).
- **The region of the VM is not the region of the model.** In UK South, new Azure OpenAI models are mostly "Global", so prompts can be processed elsewhere. EU regions offer ["Data Zone"](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure-region-availability) deployments. These [can also use EFTA countries](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/deployment-types#data-zone-deployments) such as Norway and Switzerland, so only a regional deployment fits a strict "EU only" rule. Claude in Azure has only [Global and US](https://platform.claude.com/docs/en/build-with-claude/claude-in-microsoft-foundry) deployments. Claude on [Amazon Bedrock](https://platform.claude.com/docs/en/build-with-claude/claude-in-amazon-bedrock) has an EU profile.
- **UK South is outside Microsoft's EU Data Boundary,** which covers [the EU and EFTA](https://learn.microsoft.com/en-us/privacy/eudb/eu-data-boundary-learn).
- **Backups limit deletion.** They are kept for 45 days, with a copy in a second region. Once the storage policy is locked, after the pilot end date, nobody can delete one in its first 30 days ([storage.tf](../../hosting/paperclip-hermes/terraform/modules/trust/storage.tf)).
- **One installation serves one group of people who trust each other.** The coding agents share the Paperclip container, and there they can read its master key and the AI logins. Text in a repository or on a web page can mislead an agent into doing so.
- **Tailscale and GitHub are vendors too.** Companies need a paid Tailscale plan, because the free one is for ["non-commercial use"](https://tailscale.com/pricing).

## What works today

**Option A** has code for every part and offline tests. [Limits](../site/limits.md) lists what is switched off. Know these conditions before you start:

- GitHub Enterprise ([$21 per user a month](https://github.com/pricing), with a 30-day trial), because required reviewers on a private repository [need it](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments). The agents need a second GitHub account. It [takes a second seat](https://docs.github.com/en/billing/reference/github-license-users) if it joins the same organization.
- The Owner role on each Azure subscription, and the Entra Application Administrator role for the budget webhook, which is optional after v0.11.0.
- By default it is not a 24/7 service. It stops after 8 hours by default and after 14 at most, and nothing starts it again. The setting [`always_on`](../operator/first-deploy.md#run-the-server-24-hours-a-day) removes this daily stop, but it is not supported yet. The stop after 30 days without a renewal and all cost stops stay.
- A new subscription has no cost forecast at first, and some types, such as Azure for Students, [cannot pass the cost checks](https://learn.microsoft.com/en-us/azure/cost-management-billing/costs/understand-cost-mgt-data).

**Option B** is not supported yet. It is called supported when these gaps are closed and one install on a real machine is recorded:

- There is no guide from the download to a running system, and the kit README has the steps around Tailscale in the wrong order.
- `sfctl configure-install` accepts only an Azure VM, and the nightly backup needs an Azure storage account.
- Closed on 2026-12-26 ([issue 237](https://github.com/agenticcodingops/software-factory/issues/237)): the installer of the kit now creates `/opt/software-factory/current`, which the nightly backup uses, when it is missing. A [CI job](../ci.md#kit-installation-on-a-new-host) runs the whole installer. This concerns option A too.
- Nobody has tested whether the containers can reach the local network.
- The kit does not encrypt the disk, and it does not create the `admin` user that the documented commands expect.

## AWS later

There is no date for AWS. The Compose kit mostly does not depend on Azure, but the Terraform stacks and many Python tools do. AWS needs its own stacks and another design for backup upload, commands on the host, the first-start file and the sign-in from GitHub. Until then, an EC2 machine with Ubuntu 24.04 is option B, and nobody has tested it.

## Alternatives not taken

- **Azure App Service for Paperclip.** About £61 all day and £54 at 8 hours a day, against £56 and £25 for the small VM. Microsoft advises against [databases such as SQLite](https://learn.microsoft.com/en-us/azure/app-service/configure-connect-to-azure-storage) on its storage, so Hermes would need another home.
- **Azure Container Apps Sandboxes.** Strong isolation, but [no availability promise](https://learn.microsoft.com/en-us/azure/reliability/reliability-container-apps-sandboxes), and the same price per second as the Consumption plan.
- **Azure Kubernetes Service.** It fits organizations that already run it. For one installation it costs more than the VM.
- **Weaker approvals for smaller GitHub plans.** Approval before a deployment is a main control of ADR 0001.

## Open questions

- **For Anthropic:** may one subscriber use a self-hosted open-source tool that starts the unmodified Claude Code on a schedule, on the subscriber's own plan? Does the answer differ for Claude Team?
- **For OpenAI:** does a kit that a person or a company hosts for itself count as a "hosted service" or as "remotely hosted"? May a ChatGPT login be stored on such a server, or in a managed container service?
- **For the first live test:** does each sign-in work and survive a restart? How much memory and CPU do the applications use?
