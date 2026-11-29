# Research dossier: open-source software factories and agent harnesses (as of 28 Nov 2026)

> **Later review (2026-11-29).** [factory-adoption-review.md](factory-adoption-review.md) checks this dossier through the adoption plan and records
> revised acceptance criteria and the operator's decisions: it rejects A01, A06 and A07, defers A03, accepts A02, A04,
> A05 and A08 with changes, and accepts immutable releases for challenge 1. This file is kept as the original research.

Most of what follows comes from READMEs, docs and template pages. I did not read the source trees directly. Items I could not verify are marked "unverified". Check licenses and file paths against the repo (`LICENSE`, `git ls-files`) before you rely on them.

## Summary table

| Repo | URL | License | Orchestration |
| :-- | :-- | :-- | :-- |
| warp-factory-examples | [https://github.com/warpdotdev/warp-factory-examples](https://github.com/warpdotdev/warp-factory-examples) | Unverified | Factory-as-code YAML and Markdown, run on the hosted Oz platform |
| oz-agent-worker | [https://github.com/warpdotdev/oz-agent-worker](https://github.com/warpdotdev/oz-agent-worker) | Unverified | A daemon that receives tasks over WebSocket. Backends: Docker, Kubernetes, Direct, Command |
| addyosmani/factory | [https://github.com/addyosmani/factory](https://github.com/addyosmani/factory) | MIT [^1_1] | Shell, charter file and CLI-native routines |
| eve-software-factory-template | [https://github.com/vercel-labs/eve-software-factory-template](https://github.com/vercel-labs/eve-software-factory-template) | Unverified | Four-station agent pipeline on Vercel |
| render-examples/software-factory | [https://github.com/render-examples/software-factory](https://github.com/render-examples/software-factory) | Unverified | Render Workflows plus Sandboxes |
| mastra-ai/softwarefactory-template | [https://github.com/mastra-ai/softwarefactory-template](https://github.com/mastra-ai/softwarefactory-template) | Unverified | Factory Server with a staged board |
| mitkox/esf | [https://github.com/mitkox/esf](https://github.com/mitkox/esf) | MIT [^1_2] | Temporal plus CubeSandbox microVMs |
| Agent-Field/CodeAF | [https://github.com/Agent-Field/codeaf](https://github.com/Agent-Field/codeaf) | Apache-2.0 [^1_3] | CLI harness with specialist skills |
| open-inspect/background-agents | [https://github.com/open-inspect/background-agents](https://github.com/open-inspect/background-agents) | MIT [^1_4] | Cloud sandbox sessions with a control plane |
| DeepSoftwareAnalytics/swe-factory | [https://github.com/DeepSoftwareAnalytics/swe-factory](https://github.com/DeepSoftwareAnalytics/swe-factory) | Unverified | Multi-agent data and benchmark pipeline |
| FlorianBruniaux/claude-code-ultimate-guide | [https://github.com/FlorianBruniaux/claude-code-ultimate-guide](https://github.com/FlorianBruniaux/claude-code-ultimate-guide) | Unverified | Documentation only |

## Warp: warp-factory-examples and oz-agent-worker

**Architecture.** A factory is a versioned tree of YAML and Markdown files rooted at `factory.yaml`, with schema `v1alpha1`.[^1_5]

- The root names the factory, scopes it to repositories and sets defaults. Example fields are `schemaVersion`, `name`, `repositories[]`, and `agentDefaults` with `model`, `runner` and `environmentId`.[^1_5]
- Exactly one agent per factory declares `agentType: FOREMAN` (alias `MAIN`).[^1_6]
- Layout includes `agents/`, `automations/<name>/automation.md` and `runners/<name>.yaml`.[^1_6][^1_5]
- Stages assign a worker to each piece of work (`stages.NAME.worker`). The workflow's top-level `worker` must name the declared foreman.[^1_5]
- Warp syncs the definition from a GitHub-backed repo, branch and directory.[^1_6]

**Reusability.**

- Examples are numbered directories. `00` covers the five default agents. One extends the defaults with a custom agent and configures models, compute, skills and automated scoring. `07-self-hosted-worker` shows `workerHost` routing.[^1_6]
- Warp's announcement lists "any model and any harness", evals and benchmarks on your own data, and built-in self-improvement and memory.[^1_7]
- Custom workers are a directory plus YAML frontmatter plus a Markdown instruction body.[^1_5]

**Practices to copy.**

- The repo ships `validate_factory_files.py`, and a `factory-files` skill validates definitions. Run this in CI.[^1_8][^1_5]
- `oz-agent-worker` is a daemon with a `worker_id` and `max_concurrent_tasks`. Its Docker backend takes volumes (e.g. `:ro`) and environment, and its Command backend takes `dispatch_command`, `cancel_command` and `dispatch_timeout`. A Helm chart sits at `charts/oz-agent-worker`.[^1_9][^1_10]
- Self-hosting keeps execution and secrets on your infrastructure.

**Caveats.** The control plane is Warp's hosted Oz service. The Warp client is AGPL-3.0, and I could not confirm the license of these two repos.[^1_11]

## addyosmani/factory

- **Architecture.** It installs into an existing GitHub repo with `install.sh --dry-run .`. The workers are fresh Claude Code or Codex sessions, and the routines are CLI-native. The repo is 100% shell.[^1_1][^1_12]
- **Charter.** `docs/factory/CHARTER.md` is human-owned. It holds `TIER` (`revival`, `greenfield`, `oss` or `client-production`), load-bearing paths, automatable work, definition of done and stop conditions. Autonomy tracks consequence, not difficulty.[^1_12][^1_13]
- **Gates.** `.claude/scripts/gates.sh` runs types, lint, tests, build, audit, mutation and architecture checks at three levels. Required gates are listed in `.factory/gates.conf`, and you run `gates.sh fast` or `gates.sh full`.[^1_13][^1_12]
  - It ends with a verdict line that skills must quote verbatim.
  - A missing required gate gives `MISCONFIGURED` with exit 2.[^1_12]
- **Back-pressure.** `STOP_IF` caps the number of items awaiting review, and the implement routine refuses to start when the queue is full. Start at 3.[^1_13][^1_12]
- **Merge** is never automated, on any tier. An independent verifier provides the cold review.[^1_12]
- **Known defects.** An adversarial-review issue reports that the PR-verify routine never fires as documented and that `prove-test.sh` accepts any non-zero exit as proof. Audit the deterministic layer before you fork it.[^1_1]
- **Related.** `addyosmani/factory-demo` is a worked example. The essay is at [https://addyosmani.com/blog/agentic-autonomy-levels/](https://addyosmani.com/blog/agentic-autonomy-levels/), which defines Levels 0–5 on agency and orchestration axes.[^1_14]

## vercel-labs/eve-software-factory-template

- **Pipeline.** The orchestrator "Foreman" sends work through four stations: Classifier, Analyst, Implementer and Reviewer. Each has its own instructions, sandbox and tools.[^1_15]
- **Triggers.** A `factory` label on an issue, an @mention, or a Linear delegation.[^1_15]
- **Cold review.** The Reviewer uses a different model vendor from the Implementer. A third-party write-up says it sees only the branch, never the Implementer's reasoning.[^1_16][^1_15]
- **Output.** A draft PR, and a human decides when to mark it ready and merge.[^1_15]
- **Config.** `.env.example` has `GITHUB_CONNECTOR`, `LINEAR_CONNECTOR`, `FACTORY_REPO`, and optional `FACTORY_SETUP_COMMAND`, `FACTORY_LABEL` and `FACTORY_BRANCH_PREFIX` (default `factory/`).[^1_17]
- **Credentials.** Access goes through Vercel Connect connectors, backed by a GitHub App you install on the target repo. I did not verify the exact per-station token scopes or branch-isolation mechanics, so read the repo for those.[^1_17]
- **Extensions.** A KERNEL cloud browser and Vercel's hosted MCP.[^1_18]

## render-examples/software-factory

- **Architecture.** Render Workflows owns long-running execution and retries. A short-lived Sandbox holds the checkout, the agent and every command it runs.[^1_19]
- **Task flow.** The Workflows service restores a Sandbox from a prepared repository snapshot, runs the agent, validates the result and performs every GitHub write. A push to the base branch rebuilds the snapshot.[^1_19]
- **Credential isolation.** GitHub write credentials never enter the Sandbox. Agents run as an unprivileged user, and the runner strips provider keys from tool environments. Models are configured in `app/agents/models.ts`.[^1_19]
- **Egress caveat.** The template page says Sandboxes use allow-all egress. That contradicts your premise of egress allow-listing, so don't assume it is implemented here. The page also warns it is unsafe for untrusted PRs or private code until you read the trust-boundary docs.[^1_19]
- **Siblings.**
  - `render-examples/pydantic-software-factory` is built on Pydantic AI.[^1_20]
  - `render-examples/sandcastle-workflows` fans out one task per labelled issue. Its `renderSandbox()` provider implements Sandcastle's isolated-provider contract, and the workflow pushes branches and opens PRs itself. Sandcastle is [https://github.com/mattpocock/sandcastle](https://github.com/mattpocock/sandcastle).[^1_21]

## Mastra Factory

- **Repos.** `mastra-ai/softwarefactory-template` has `.agents/skills/mastra-factory` and `.claude/skills/mastra-factory`. `mastra-ai/template-factory` is the newer template. It has `AGENTS.md` and is scaffolded with `npm create factory`.[^1_22][^1_23]
- **Architecture.** Factory Server plus a board of intake, triage, planning, building, review and completion. Each stage has configurable rules and human approvals. The default flow has a person approve the plan, each session runs in its own sandbox clone, and each PR gets a separate review session.[^1_23][^1_24][^1_25]
- **Platform dependence.** The default uses Mastra platform services for auth and sandboxes plus Postgres. `npm create factory -- --no-platform` scaffolds the self-hosted variant.[^1_23]
- **Build-it-yourself pattern.** `src/mastra/` has `agents/` (triage, codeGen and others), `workflows/` (typed step chains with validated handoffs, a 15-minute cron monitor, and an `sdlcWorkflow` router), `storage.ts`, `memory.ts` and a single registry in `index.ts`.[^1_26]
- **Not verified:** whether it uses Temporal. Mastra's own pieces are workflows and a Postgres-backed server, so Temporal appears only in ESF below.

## mitkox/esf

- **Architecture.** Task → Temporal → CubeSandbox microVM → coding agent → verification → patch plus execution evidence. It is a fork of Machinist by Owain Lewis.[^1_2][^1_27]
- **Layout and config.** `factory.toml` holds the Cube endpoint, template, proxy, harness and verification profile. `deployments/dev/temporal/` has the Docker Compose stack, and docs are in `docs/operator-guide.md`. The CLI is built with `make build`, and `./bin/factory` has `init`, `config validate`, `doctor` and `worker`.[^1_27][^1_28]
- **Harnesses.** Claude Code, Codex, opencode and an opt-in Pi harness with bounded recovery inside the same microVM.[^1_27]
- **Security.**
  - `credential_mode = "cube_egress"` injects HTTPS headers so the real key stays outside the microVM, with runtime default-deny egress.[^1_28]
  - Temporal is bound to loopback and is never reachable off-host.[^1_28]
  - Sandbox destroy is retried up to 8 times, then verified by listing live sandboxes rather than trusting the call.[^1_28]
  - The factory never creates templates. The operator controls the sandbox template, which is a deliberate deployment change.[^1_28]
  - Useful make targets are `cube-netprobe` and `cube-sandboxes` (a leak check).[^1_28]
- **Prerequisites.** It needs an existing CubeSandbox 0.7.3 deployment. The version is v1.0.0-rc.2, so it is pre-release.[^1_27]

## Agent-Field/CodeAF

- **What it is.** A coding harness built for open models (DeepSeek, Qwen, GLM, Kimi and others), at v0.4.2 under Apache-2.0. The factory sizes work, splits it, runs the parts where they cannot collide, tests the results and merges what passed.[^1_3][^1_29][^1_30]
- **Skills.** Built-in `/senior-dev`, `/sec` and `/review`. SkillsMP indexes 25 skills in the repo.[^1_29][^1_3]
- **Pluggability.** The parent project [https://github.com/Agent-Field/agentfield](https://github.com/Agent-Field/agentfield) is a control plane. Its `app.harness("task")` call defaults to CodeAF, and `provider=` swaps in `claude-code`, `codex`, `gemini`, `opencode`, `pi` or `omp`. The install script takes `--no-codeaf`.[^1_31]
- **Not verified:** its sandboxing and credential model. Read the repo.

## OpenInspect (open-inspect/background-agents)

- **What it is.** An open-source take on Ramp's Inspect, using OpenCode as the agent runtime. Agents run in isolated cloud sandboxes with a full dev environment and are triggered from the web, Slack, GitHub, Linear, webhooks or schedules.[^1_4][^1_32]
- **Config.** Repos define optional `.openinspect/setup.sh` and `start.sh` lifecycle scripts. Secrets are AES-256-GCM encrypted and injected as environment variables per session.[^1_4]
- **Stack.** A Next.js web client with GitHub OAuth. Docs are at [https://docs.backgroundagents.dev/](https://docs.backgroundagents.dev/).[^1_33][^1_34]
- **Role.** It is the execution layer, not a full SDLC pipeline. Pair it with your own gates and review.

## Reference material

- **swe-factory** ([https://github.com/DeepSoftwareAnalytics/swe-factory](https://github.com/DeepSoftwareAnalytics/swe-factory), FSE 2026). It differs from the others. It is an automated pipeline that builds issue-resolution training data and benchmarks. Its SWE-Builder multi-agent system includes a Repository Explorer and builds environments automatically. It also supports running agents on the resulting environments. Use it for the eval and feedback side, not for delivery.[^1_35]
- **claude-code-ultimate-guide** ([https://github.com/FlorianBruniaux/claude-code-ultimate-guide](https://github.com/FlorianBruniaux/claude-code-ultimate-guide)). The harness is described as the layer that controls context, tools, permissions, state, stopping conditions, recovery and evaluation. Its software-factories page separates four layers: model, runtime harness, repository harness and orchestrator. It has six orchestration levels and tells you to avoid adding a control plane too early. A resource evaluation covers OpenAI's factory, with agentic review where risk classification escalates to more reviews or a human.[^1_36][^1_37][^1_38]
- **Mastra's overview** of Stripe, Ramp and Shopify factories reduces them to one loop: bounded task, checks, repair, review routing.[^1_25]

## Patterns to reuse

| Concern | Best reference |
| :-- | :-- |
| Declarative schema and evals | Warp `factory.yaml` and validator |
| Autonomy tiers and back-pressure | addyosmani/factory `CHARTER.md`, `STOP_IF` |
| Deterministic gates | addyosmani/factory `gates.sh` and `gates.conf` |
| Cold reviewer on a different vendor | eve template |
| Credentials held outside the sandbox | Render software-factory, ESF `cube_egress` |
| Durable orchestration and leak-checked teardown | ESF (Temporal) |
| Harness-swappable loop | AgentField `provider=` |
| Per-session secrets and lifecycle scripts | OpenInspect |

Suggested agent task order:

1. Run `git ls-files` and read each `LICENSE` file.
2. Confirm the license, then fork ESF or Render for the orchestration skeleton.
3. Port the addyosmani charter and gates on top.
4. Add the Warp-style YAML validation in CI.

Further sources consulted: [^1_39][^1_40][^1_41][^1_42][^1_43][^1_44][^1_45][^1_46][^1_47][^1_48][^1_49][^1_50][^1_51][^1_52][^1_53][^1_54][^1_55][^1_56][^1_57]

[^1_1]: <https://gitshow.dev/addyosmani/factory>

[^1_2]: <https://githits.com/software-factories/esf/>

[^1_3]: <https://agentfield.ai/codeaf>

[^1_4]: <https://followagents.com/en/agents/background-agents>

[^1_5]: <https://docs.warp.dev/factories/factory-as-code/>

[^1_6]: <https://github.com/warpdotdev/warp-factory-examples>

[^1_7]: <https://x.com/warpdotdev/status/2089727695852548451>

[^1_8]: <https://github.com/warpdotdev-demos/warp-factories-setup/blob/main/factory-examples/README.md>

[^1_9]: <https://docs.warp.dev/factories/self-hosting/reference/>

[^1_10]: <https://github.com/warpdotdev/oz-agent-worker>

[^1_11]: <https://www.warp.dev/blog/warp-is-now-open-source>

[^1_12]: <https://github.com/addyosmani/factory>

[^1_13]: <https://github.com/addyosmani/factory/blob/main/QUICKSTART.md>

[^1_14]: <https://addyosmani.com/blog/agentic-autonomy-levels/>

[^1_15]: <https://vercel.com/templates/eve/eve-software-factory>

[^1_16]: <https://hysenlabs.com/projects/vercel-labs-eve-software-factory-template>

[^1_17]: <https://github.com/vercel-labs/eve-software-factory-template/blob/main/.env.example>

[^1_18]: <https://vercel.com/kb/software-factory>

[^1_19]: <https://render.com/templates/software-factory>

[^1_20]: <https://github.com/render-examples/pydantic-software-factory/blob/main/README.md>

[^1_21]: <https://render.com/templates/sandcastle-workflows>

[^1_22]: <https://github.com/mastra-ai/softwarefactory-template>

[^1_23]: <https://github.com/mastra-ai/template-factory>

[^1_24]: <https://mastra.ai/factory>

[^1_25]: <https://mastra.ai/articles/software-factory-examples>

[^1_26]: <https://mastra.ai/blog/software-factory>

[^1_27]: <https://github.com/mitkox/esf>

[^1_28]: <https://github.com/mitkox/esf/blob/main/docs/operator-guide.md>

[^1_29]: <https://skillsmp.com/creators/agent-field/codeaf>

[^1_30]: <https://github.com/Agent-Field/codeaf/>

[^1_31]: <https://github.com/Agent-Field/agentfield>

[^1_32]: <https://github.com/ColeMurray/background-agents>

[^1_33]: <https://openinspect.dev/>

[^1_34]: <https://docs.backgroundagents.dev/>

[^1_35]: <https://github.com/DeepSoftwareAnalytics/swe-factory>

[^1_36]: <https://github.com/FlorianBruniaux/claude-code-ultimate-guide>

[^1_37]: <https://cc.bruniaux.com/guide/workflows/agentic-software-factories/>

[^1_38]: <https://github.com/FlorianBruniaux/claude-code-ultimate-guide/blob/main/docs/resource-evaluations/2026-09-15-openai-agentic-software-factory.md>

[^1_39]: <https://github.com/DeepSoftwareAnalytics>

[^1_40]: <https://deepsoftwareanalytics.github.io/Awesome-Issue-Resolution/>

[^1_41]: <https://raw.githubusercontent.com/DeepSoftwareAnalytics/swe-factory/refs/heads/main/README.md>

[^1_42]: <https://github.com/appsumo/openinspect>

[^1_43]: <https://murraycole.com/projects/openinspect>

[^1_44]: <https://deepwiki.com/deepsoftwareanalytics/swe-factory>

[^1_45]: <https://docs.backgroundagents.dev/getting-started/quickstart>

[^1_46]: <https://agentfield.ai/>

[^1_47]: <https://github.com/mastra-ai/softwarefactory-template/activity>

[^1_48]: <https://mastra.ai/templates/agent-harness>

[^1_49]: <https://github.com/vercel-labs/eve-software-factory-template/tree/main/>

[^1_50]: <https://docs.warp.dev/factories/factory-agents/creating-custom-agents>

[^1_51]: <https://gitdiagram.com/warpdotdev/warp-factory-examples>

[^1_52]: <https://github.com/addyosmani/factory-demo/blob/main/LICENSE>

[^1_53]: <https://github.com/render-examples/software-factory/blob/main/README.md>

[^1_54]: <https://github.com/warpdotdev/warp/blob/master/LICENSE-AGPL>

[^1_55]: <https://githits.com/software-factories/warp-oz/>

[^1_56]: <https://github.com/warpdotdev/warp-stanford/blob/master/README.md>

[^1_57]: <https://deepwiki.com/addyosmani/factory/8-glossary>
