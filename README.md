# Factory for Omnigent

A cloud software factory with Plan, single or stacked PR, and bounded Auto. Work starts in an Omnigent chat. Edit the plan beside the conversation, review the pinned base and checks, and select **Send off**. The background run reports into the original chat while a private controller coordinates the work.

Pin included Codex models by role and authorize one repair round per task. [Send off model routing](docs/send-off-routing.md)

## Start in a native chat

Open an Omnigent chat you own and choose **Plan work**. The Factory drawer holds the plan, current runs, accounts, and collaboration. The same chat shows reviewer objections, requests for a decision, and verified draft receipts. You can open permitted worker chats and use Omnigent's native PR review. The add-on also includes a sidebar view for project history and replay.

Use **Filter runs** in the Factory monitor to find activity by project, task title, run ID, or source chat. Each result keeps its status group and opens its exact run. You can return to the filtered list after reviewing a draft.

The controller uses disposable build workspaces, independent verification and exact-commit evidence. The native router uses Omnigent authentication and the session owner grant. The controller API stays on loopback. [Native add-on setup](integrations/omnigent/native/README.md) · [System sheet](docs/system-sheet.md) · [One-VPS setup](deploy/omnigent/README.md)

## Set Send off policies

Open **Factory board → Policies** in Omnigent. Set global defaults, then choose a project to override its run limits, skills, and PR actions.

- Check the skills you want Factory to use. Projects follow the global selection until you change it. Use **Add skill** to write instructions or import the text from a `SKILL.md` file, then choose when the skill runs. Select **Edit** beside any skill to view or change its instructions and roles. Each edit saves a new version. Save the policy to use your selection on future plans. The version picker in **Edit** also lets you select the original or an earlier edit.
- Factory checks the exact candidate before opening or updating a GitHub PR. UI changes run the bundled Unslop review and attach a screenshot. Backend, API, and database changes include a Mermaid diagram. Mixed changes include both. Evidence is committed under `docs/factory-evidence/<run-id>/` as `after.png`, optional `before.png`, and `architecture.mmd`. If evidence is missing, add it in the takeover workspace and submit the candidate for verification again.
- When the run reaches its time limit, open its originating chat and choose **Approve more time**. Pick the length of the new window. Factory retains the last candidate or the builder's partial changes after the worker stops and resumes the same attempt. The extra time applies to that plan.

Policies are pinned when saving a draft plan. The controller checks them again at approval, dispatch, and GitHub writes. Update and review a saved draft again after its effective policy changes. Active plans whose effective policy changes need a newly approved plan. Unlimited tasks removes the run's task cap for intake. An individual submitted plan still accepts up to 30 tasks. Unlimited time removes the project deadline while worker and account limits still apply.

Factory-managed GitHub merges require a single non-stacked PR and current receipts for every configured GitHub check on its exact head. The publisher needs to read strict branch protection, and the branch must require those checks from the configured apps and enforce protection for administrators. Use **I merge in GitHub** for branches where these requirements aren't configured.

## Try the full workflow

Run the [authenticated Omnigent demo](integrations/omnigent/native/README.md#open-the-authenticated-demo) with a fresh data directory. Open a chat you own, choose **Plan work**, and send off a plan. Use the native Factory board to review the run, inspect its evidence, or change policies.

The demo uses real Git commits and independent Python test processes. Its agents use scripted responses and its draft PRs stay inside Factory. The fixture is an order-processing library with three tasks. Demo mode runs only that fixture unless you explicitly take over and edit a workspace.

For a stacked plan, each child waits for a base that contains its merged prerequisites, including recorded squash merges. Merge a prerequisite and let Factory reverify its dependents. If the approved base of an independent task moves, review a follow-up plan in the source chat before retrying it.

## Run on a private VPS

Run one controller against a persistent data directory. Use a Python virtual environment and keep the controller API on loopback. Publish Omnigent through your private HTTPS access layer, such as Tailscale Serve. Keep the data directory owned by the controller user. Set `FACTORY_DATA` to its absolute path and give the service user Git, OpenSSL and access to a dedicated, preferably rootless, Docker engine. Use a process supervisor and one Uvicorn worker. Back up the complete data directory while the service is stopped. It contains the SQLite database, Git evidence objects, and takeover workspaces.

Set these values in the service environment or the private environment settings.

| Setting | Use |
| --- | --- |
| `FACTORY_CONFIG` | Absolute path to an operator-owned JSON configuration containing `live`. The example describes the required values. |
| `FACTORY_USER`, `FACTORY_PASSWORD` | Internal API authentication for the Omnigent bridge. Live mode requires a password of at least 20 characters. |
| `FACTORY_STAGE_TOKEN` | Separate, high-entropy bearer token for Omnigent's staging-only MCP tool. |
| `FACTORY_DATA` | Durable path for the database and run workspaces. Use separate directories for live and demo. |

Live chat send-off requires the configured, authorized subscription route. On low quota, the controller pauses with the retained workspace and check state. Resume the same run after a reset or manual account switch. [Account configuration](docs/accounts.md)

Preload operator-approved Docker images by digest. The fixture uses the Goose 1.61.1 managed worker against a mock model. Live Codex requires a matching Codex-native worker profile. Preload verifier dependencies and trusted check scripts into the offline verifier image. To require proof of a bug, set a check's optional `base_failure_contains` to a distinctive output marker. Use `task_keys` to apply that check only to its relevant tasks. The controller blocks publication for protected paths, a changed remote base, or an unexpected draft branch head.

Choose a publication identity for the repository. A repository-scoped GitHub App uses Contents write, Pull requests write, and Checks read. A dedicated VPS GitHub CLI login lets the chat owner review the exact diff and approve publication under their GitHub account. Keep the publisher credential private to the controller and keep workflows triggered by Factory branches free of privileged credentials. Factory opens drafts, reports CI and observes merges. The operator merges in GitHub. [Publish as a GitHub user](docs/owner-publishing.md)

To enable labeled issue intake, grant the App Issues read and set the optional `github_issue_label` in the live config. Agree on who can apply this label in the repository. Factory polls only for one approved Auto project at a time, deduplicates open issues, and stays within that project's time and task caps.

The managed adapter uses a staging-only MCP tool, a Docker sandbox provider, and Omnigent's SDK. Set `live.omnigent` to use its native worker sessions. The controller stops dispatch when sandbox termination cannot be confirmed. An optional Firstmate-inspired agent profile scopes staging to one authorized chat. [Managed adapter](integrations/omnigent/README.md) · [Firstmate setup](integrations/firstmate/README.md)

## Observability and improvement

Run events and command receipts are stored alongside the verified base and candidate SHAs. The board's Health view reads the controller's own stage counters, verification outcomes, and worker health. [OpenTelemetry and MLflow setup](docs/observability.md)

Use **Replay candidates** on a settled run with multiple verified candidates to rerun checks on those exact commits. Turn a replay into a reviewable improvement plan. Run and project IDs correlate spans with Factory evidence. Harbor is a reference for expanding the replay suite. [Industry sources and acceptance checks](docs/industry-research.md)

Open **Learning** in an Orbit chat to turn your correction or a GitHub or CodeRabbit review into an approval-ready follow-up. Save reusable procedures as private skills and choose where to apply them in **Policies**. [Learn from feedback](docs/observability.md#learn-from-feedback)

## Required GitHub checks

To wait for GitHub before handing back a live draft, add an operator-owned list to the live configuration. Each entry identifies a GitHub check run by exact name and publishing GitHub App ID.

```json
"required_ci_checks": [{"name": "Repository acceptance", "app_id": 12345}]
```

Use the App ID that actually publishes your repository’s check. The project pins this list at approval. Existing approved projects keep their original publication behavior. Configure checks that report on the draft head SHA. Legacy commit statuses and results published only on a synthetic merge commit do not satisfy this gate.

Factory records each check’s name, App ID, run ID when available, and outcome. A draft waits until every required check succeeds for the verified commit. Missing or queued reports, infrastructure errors, and inconclusive check runs keep the draft waiting. A completed failure can send that exact candidate through a repair round within the approved time and round limits. The builder receives the check identities and the failed commit. Factory reruns the execution profile’s approved local checks and independent review before updating the owned draft, then waits for the same approved GitHub check identities on the new head. GitHub Actions logs are outside this receipt. The operator still merges on GitHub.

Factory refreshes open drafts while other approved tasks build or run local checks. An optional second CI observer lets separate drafts refresh independently. Factory orders each draft’s CI receipts and serializes publication. [Parallel controller settings](deploy/README.md#parallel-controller-stages)

A local verifier deadline can retry the same candidate up to twice when Docker confirms removal of the timed-out container. Factory pins the approved check digest, worker runtime and verifier settings. If the project expires during cleanup, the retry waits for renewal and local capacity. Older approvals without a check digest and ambiguous container removal stop for operator review. An empty Docker listing cannot establish whether an unregistered launch settled.

## Execution profiles

`profiles.example.json` registers two example `SKILL.md` files. Set `FACTORY_CONFIG` to an operator-owned configuration with the absolute `skills_dir`. A profile pins the skill content by SHA-256 and selects the planner, researcher, builder, or reviewer roles that receive its instructions. Skill scripts and candidate-repository skill files are outside this registry's execution path.

Select **Ponytail + P-Stack** in **Budget and profile** to run a read-only researcher inside Send off before the first build. The researcher checks for existing solutions and records what the builder should reuse, adapt, or create. Factory gives that decision to the builder and reviewer. A restarted worker or an automated repair on the same approved base and attempt can reuse the recorded decision. Builders and repairs receive Unslop Design guidance when their approved edit scope identifies UI work, including the native chat overlay. The reviewer receives the same guidance when the pinned candidate changes UI files. The chat displays the research and opens the worker session. The managed worker performs the research and implementation.

On the split Codex subscription route, the profile preview shows **Repository and public sources**. Approving that plan permits Codex's hosted web search in the read-only researcher. Set `live.omnigent.public_research` to `false` for repository-only research. Repository executors keep their existing per-job network policy. Other routes use the repository. Rebuild the split worker image from this revision to record proof of completed public search. The research summary remains available while the existing worker image is in use. [Managed worker setup](deploy/omnigent/README.md)

In live mode, add an ordered `checks` list to a profile as shown in `live.example.json`. Each entry must match a unique name in the operator's `live.checks` list. Profiles without a `checks` list inherit all live checks. You can configure skills, checks, or both in the same profile. A selected check retains its `task_keys` filter and expected base failure marker. Every execution task needs at least one applicable check. An explicit selection must include every applicable mandatory check. This includes checks requiring exact output lines and task-scoped checks that specify an expected base failure.

When adding a skill, run `sha256sum` on its `SKILL.md` on the VPS and copy that digest into the profile entry. Run the deployment preflight against the edited config before starting Factory. It checks the skill digests and verifies that every selected check name resolves. [Deployment preflight](deploy/README.md)

Open **Budget and profile** in the native plan editor to inspect the named skills, their roles, and the checks for the plan's task keys. Live profiles show the bundled Unslop guidance for matching changes. Factory binds the guidance version in the approval. Builders use their scoped UI paths, and reviewers use the candidate’s actual changed paths. Existing plans retain the roles in their approval. Newly saved and approved plans show the details from their own revision. Earlier approvals retain their recorded check receipts. The worker entry lists the instructions selected for its request. Independent check and review receipts gate publication for the exact candidate.

Approval pins the profile's skill digests and roles, plus the verifier image and selected check definitions. Live verification runs every applicable approved check on the candidate. It prepares a base workspace only when at least one applicable check specifies an expected base failure, and runs those checks on the base. If the approved configuration changes, start a fresh plan for approval.

| Reference | Pattern used |
| --- | --- |
| [Omnigent extension SDK](https://github.com/omnigent-ai/omnigent/blob/main/docs/extending/browser_extensions.md) | Packaged sidebar, sandboxed host calls, companion cockpit for service-owned state |
| [Goose](https://github.com/aaif-goose/goose) and [Stripe Minions](https://stripe.dev/blog/minions-stripes-one-shot-end-to-end-coding-agents-part-2) | Headless harness, disposable workspaces, explicit verification gates |
| [Open-Inspect](https://github.com/open-inspect/background-agents/blob/main/docs/HOW_IT_WORKS.md) | Cloud-owned runs and reconnectable evidence |
| [OpenTelemetry](https://opentelemetry.io/), [MLflow](https://github.com/mlflow/mlflow), and [Harbor](https://github.com/laude-institute/harbor) | Standard traces, run comparison, verifier-driven replay |

## Checks

```sh
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m ruff check
.venv/bin/python -m unittest discover -s tests -v
PYTHONPATH=integrations/omnigent/native/src .venv/bin/python -m unittest discover -s integrations/omnigent/native/tests -v
```

Factory acceptance runs on pull requests, merge queues, and pushes to `main` and `factory/**`. It runs Ruff and actionlint, tests the controller and authenticated native bridge, and opens the compiled Omnigent fixture in Chromium. It also runs the Omnigent SDK, managed runner, split-worker, and Firstmate contract suites.

| Workflow | What acceptance verifies |
| --- | --- |
| Orbit drafting | Save drafts, reject a stale Send off, edit the brief, approve the current revision, and show the verified commit in Chromium. |
| Send off | Launch builder and reviewer fixtures through the live worker adapter, reject a regression with the real verifier, and publish only the repaired commit to a local Git remote and fixture draft PR. |
| Claims | Scope claims to the source chat and actor, renew and expire leases, reject stale writes, and safely resolve contention with Factory staging. |

See the [native browser guide](integrations/omnigent/native/README.md#verify-the-integration) for the local Orbit command. On CI failure, download the `factory-orbit-failure` artifact for service logs, screenshots, and the Playwright trace. The [Omnigent integration guide](integrations/omnigent/README.md#upstream-contract-and-validation) lists the worker-specific checks.

The fixture runs use scripted worker responses and a GitHub API test double. Production acceptance requires a real model route, deployed Omnigent, the private VPS endpoint, and an authorized GitHub repository.
